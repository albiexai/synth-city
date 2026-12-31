"""Count negative reviews by exact head and bind review-limit decisions to a stopped attempt."""
from datetime import datetime
import logging
import re
from typing import Literal
from urllib.parse import urlsplit

from mcp_shim.work_remaining_protocol import public_generation
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import literal, select, update

from app.models.database import (
    AgentTeamPreset, GithubHeadReview, GithubMaintenanceEvent, GithubRequiredCheckWatch,
    GithubRevisionReview, GithubWorkItem, GithubWorkspace, TeamGithubScope,
)
from app.models.schemas import MailMessageCreate
from app.services import factory_audit_service as audit
from app.services.github_approval_service import GithubApprovalError, github_approval_service
from app.services.github_client import github_client
from app.services.github_end_stopped_item_service import _assert_not_paused
from app.services.maintenance_operations import digest

logger = logging.getLogger(__name__)
REVIEW_LIMIT = "review_rounds_exhausted"
_REVIEW_STATES = {"dispatched", "verifying", "ready_for_review", "awaiting_human_review", "escalated"}


class ReviewRoundDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    operation_id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,100}$")
    expected_dispatch_generation: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    reason: str = Field(min_length=1, max_length=240)
    outcome: Literal["allow_more"]
    additional_rounds: int = Field(ge=1)


def _generation(item):
    return public_generation(item.id, item.dispatch_nonce) if item.dispatch_nonce else None


def _state(item):
    state = item.review_round_state or {}
    return state if (state.get("generation"), state.get("pr_number")) == (_generation(item), item.pr_number) else {}


def round_evidence(item):
    """The evidence saved at the review stop, without attempt capabilities or private state."""
    return _state(item).get("evidence") if item.escalation_reason == REVIEW_LIMIT else None


def _columns(model, source):
    return (
        literal(source).label("source"), model.id.label("id"), model.head_sha, model.verdict, model.status,
        model.summary, model.evidence_url, model.cause, model.created_at,
    )


async def _reviews(db, item):
    head = select(*_columns(GithubHeadReview, "head")).where(
        GithubHeadReview.work_item_id == item.id, GithubHeadReview.dispatch_nonce == item.dispatch_nonce,
        GithubHeadReview.pr_number == item.pr_number,
    )
    revision = select(*_columns(GithubRevisionReview, "revision")).join(
        GithubRequiredCheckWatch, GithubRequiredCheckWatch.id == GithubRevisionReview.watch_id,
    ).where(
        GithubRevisionReview.work_item_id == item.id, GithubRevisionReview.dispatch_nonce == item.dispatch_nonce,
        GithubRequiredCheckWatch.pr_number == item.pr_number,
    )
    return (await db.execute(head.union_all(revision).order_by("created_at", "source", "id"))).mappings().all()


def _rounds(reviews, scope, item):
    groups = {}
    for review in reviews:
        if review["verdict"] != "changes_required" or review["status"] == "withdrawn":
            continue
        finding_scope = {"acceptance not met": "acceptance", "code added in review": "review_added_code"}.get(
            (review["cause"] or "").casefold(), "unclassified",
        )
        fragment = urlsplit(review["evidence_url"]).fragment
        url = (f"https://github.com/{scope.repo_owner}/{scope.repo_name}/pull/{item.pr_number}#{fragment}"
               if re.fullmatch(r"pullrequestreview-[0-9]+", fragment) else None)
        findings = groups.setdefault(review["head_sha"], {})
        summary = audit.sanitize_text(review["summary"])
        cause = audit.sanitize_text(review["cause"]) if review["cause"] is not None else None
        findings[(review["evidence_url"], cause, summary)] = {
            "summary": summary, "url": url, "scope": finding_scope, "cause": cause,
        }
    return [{"head_sha": head, "findings": list(findings.values())} for head, findings in groups.items()]


def _changed_lines(pull):
    additions, deletions = pull.get("additions"), pull.get("deletions")
    if all(type(value) is int and value >= 0 for value in (additions, deletions)):
        return additions + deletions
    return None


async def _recipient_ids(db, item, scope, *, owner):
    """The Mail members of the team's Leader and, with ``owner``, of the item's owner."""
    from app.services.github_dispatch_service import github_dispatch_service

    leader_slot = await db.scalar(select(AgentTeamPreset.leader_slot_id).where(AgentTeamPreset.id == scope.preset_id))
    leader = await github_dispatch_service._slot_member(db, leader_slot) if leader_slot is not None else None
    owner = await github_dispatch_service._owner_member(db, item) if owner else None
    return sorted({member.id for member in (leader, owner) if member is not None})


async def _notify(db, item, scope, evidence, *, stopped):
    from app.services.agent_mail_service import agent_mail_service

    recipients = await _recipient_ids(db, item, scope, owner=stopped)
    count, limit = evidence["round_count"], evidence["limit"]
    subject = f"Review round {'decision needed' if stopped else 'limit approaching'} for issue #{item.issue_number}"
    pr = f"https://github.com/{scope.repo_owner}/{scope.repo_name}/pull/{item.pr_number}"
    body = f"[PR #{item.pr_number}]({pr}) has {count} distinct changes-required heads with an allowance of {limit}."
    if stopped:
        body += (
            "\n\nWork is stopped; the branch, PR and any existing workspace lease are retained. The Leader should bring "
            "the recorded evidence to the authorized operator for a decision to allow further rounds or end the item."
        )
        growth = evidence["growth_changed_lines"]
        body += f"\n\nChange in PR size since the first review: {growth if growth is not None else 'unknown'} lines."
        for round_ in evidence["rounds"]:
            body += f"\n\nHead `{round_['head_sha']}`"
            for finding in round_["findings"]:
                label = finding["scope"].replace("_", " ")
                cause = finding["cause"] or "cause unspecified"
                link = f" [Source review]({finding['url']})" if finding["url"] else ""
                body += f"\n- {label} ({cause}): {finding['summary']}{link}"
    notices = []
    for recipient in recipients:
        sent = await agent_mail_service.send_message(db, MailMessageCreate(
            kind="message", recipient_member_id=recipient, subject=subject, body_markdown=body,
            payload={"kind": REVIEW_LIMIT if stopped else "review_round_warning", "work_item_id": item.id,
                     "review_rounds": evidence},
        ), commit=False, auto_nudge=False,
            delivery_key=f"review-round:{item.id}:{_generation(item)}:{recipient}:{digest(evidence)}")
        notices.append((recipient, sent.id))
    return notices


async def warn_before_first_round(db, item, scope):
    if await db.scalar(select(TeamGithubScope.max_review_rounds).where(TeamGithubScope.id == scope.id)) != 1:
        return []
    return await _notify(db, item, scope, {"round_count": 0, "limit": 1, "pr_number": item.pr_number},
                         stopped=False)


async def _lease_identity(db, item):
    lease = (await db.execute(select(GithubWorkspace.id, GithubWorkspace.leased_at).where(
        GithubWorkspace.leased_item_id == item.id))).one_or_none()
    return [lease.id, lease.leased_at.isoformat() if lease.leased_at else None] if lease else None


async def wake_review_notices(db, notices):
    if not notices:
        return
    from app.services.agent_mail_service import agent_mail_service
    from app.services.session_recovery import recover_session

    try:
        for member_id, message_id in notices:
            await agent_mail_service.auto_nudge_members(db, [member_id], message_ids=[message_id])
    except Exception as error:
        await recover_session(db, error, discard=True)
        logger.exception("Could not nudge a review-round notice recipient")


async def record_review(db, item, scope, fact, pull, *, source):
    """Run after the verdict INSERT under the review writer's current attempt lock."""
    limit = await db.scalar(select(TeamGithubScope.max_review_rounds).where(TeamGithubScope.id == scope.id))
    await db.refresh(item, attribute_names=(
        "dispatch_status", "escalation_reason", "review_round_state", "recovery_escalated_at",
    ))
    stopped = item.escalation_reason == REVIEW_LIMIT
    state = _state(item)
    limit = state.get("extended_limit", limit)
    if item.dispatch_status not in _REVIEW_STATES or (limit is None and not stopped):
        return []
    if stopped and state.get("stop_head") != fact.head_sha:
        raise GithubApprovalError(REVIEW_LIMIT)

    try:
        await _assert_not_paused(db, item.id)
    except ValueError as exc:
        raise GithubApprovalError(str(exc)) from exc

    reviews = await _reviews(db, item)
    if not state:
        state = {
            "generation": _generation(item), "pr_number": item.pr_number,
            "first_size": (_changed_lines(pull)
                           if (reviews[0]["source"], reviews[0]["id"]) == (source, fact.id) else None),
        }
    if fact.verdict != "changes_required":
        item.review_round_state = state
        return []

    groups = _rounds(reviews, scope, item)
    count = len(groups)
    limit = state["evidence"]["limit"] if stopped else limit
    size = _changed_lines(pull)
    first = state["first_size"]
    evidence = {
        "head_sha": fact.head_sha, "pr_number": item.pr_number,
        "dispatch_generation": _generation(item), "scope_revision": item.active_scope_revision,
        "round_count": count, "limit": limit, "rounds": groups,
        "first_review_changed_lines": first, "head_changed_lines": size,
        "growth_changed_lines": size - first if size is not None and first is not None else None,
    }
    distinct = all(
        (row["source"], row["id"]) == (source, fact.id) or row["verdict"] != "changes_required"
        or row["status"] == "withdrawn" or row["head_sha"] != fact.head_sha for row in reviews
    )
    if stopped:
        changed = state["evidence"] != evidence
        item.review_round_state = {**state, "evidence": evidence}
        return await _notify(db, item, scope, evidence, stopped=True) if changed else []
    if distinct and count > limit:
        from app.services.github_dispatch_service import github_dispatch_service

        state = {**state, "stop_head": fact.head_sha, "evidence": evidence,
                 "lease": await _lease_identity(db, item), "resume_status": item.dispatch_status,
                 "resume_reason": item.escalation_reason, "resume_escalated_at": (
                     item.recovery_escalated_at.isoformat() if item.recovery_escalated_at else None)}
        github_dispatch_service._apply_escalation(
            item, "review_rounds_exhausted", f"Review round limit exceeded ({count} distinct heads, allowance {limit}). Decision needed.",
            preserve_existing_reason=False,
        )
        item.review_round_state = state
        return await _notify(db, item, scope, evidence, stopped=True)
    item.review_round_state = state
    if distinct and count == limit - 1:
        return await _notify(db, item, scope, evidence, stopped=False)
    return []


async def _read_decision_head(scope, item, expected_head, token):
    pull = await github_client.get_pull(scope.repo_owner, scope.repo_name, item.pr_number, token=token)
    if not isinstance(pull, dict):
        raise ValueError("review_round_context_changed")
    head = pull.get("head") or {}
    if (pull.get("number") != item.pr_number or pull.get("state") != "open" or pull.get("merged_at")
            or head.get("sha") != expected_head or head.get("ref") != item.dispatch_head_ref
            or str((head.get("repo") or {}).get("full_name")).casefold() != f"{scope.repo_owner}/{scope.repo_name}".casefold()
            or not github_approval_service.base_ref_matches((pull.get("base") or {}).get("ref"), item.dispatch_base_ref)):
        raise ValueError("review_round_context_changed")


async def decision_notice(db, item, operation_id, body, evidence):
    """Add one decision Mail for the Leader and the owner to the decision's transaction.

    A Mail that cannot be sent is logged and left out. It does not refuse the decision.
    """
    from app.services.agent_mail_service import agent_mail_service

    scope = await db.get(TeamGithubScope, item.scope_id)
    item_id, subject = item.id, f"Review round decision for issue #{item.issue_number}"
    notices = []
    for recipient in await _recipient_ids(db, item, scope, owner=True):
        # A broken transaction also fails the savepoint's rollback, which raises and refuses the decision.
        savepoint = await db.begin_nested()
        try:
            sent = await agent_mail_service.send_message(db, MailMessageCreate(
                kind="message", recipient_member_id=recipient, subject=subject, body_markdown=body,
                payload={"kind": "review_round_decision", "work_item_id": item_id, **evidence},
            ), commit=False, auto_nudge=False,
                delivery_key=f"review-round-decision:{item_id}:{operation_id}:{recipient}")
            await savepoint.commit()
        except Exception:
            await savepoint.rollback()
            logger.exception("Could not send the review-round decision Mail for item %s to member %s",
                             item_id, recipient)
            continue
        notices.append((recipient, sent.id))
    return notices


async def decide(db, item, scope, request, *, actor):
    """Resolve the decision under the attempt lock after reading current GitHub evidence."""
    await _assert_not_paused(db, item.id)
    operation_id = f"review_round:{request.operation_id}"
    fingerprint = digest([scope.id, item.id, item.created_at.isoformat(), request.model_dump(mode="json")])

    async def replayed():
        prior = await db.scalar(select(GithubMaintenanceEvent).where(GithubMaintenanceEvent.operation_id == operation_id))
        if prior is not None and (prior.work_item_id != item.id or prior.request_sha256 != fingerprint):
            raise ValueError("operation_conflict")
        return prior is not None

    if await replayed():
        return {"status": "already_decided", "outcome": request.outcome}
    current = _state(item)
    if (item.dispatch_status != "escalated" or item.escalation_reason != REVIEW_LIMIT
            or _generation(item) != request.expected_dispatch_generation or not current.get("stop_head")):
        raise ValueError("review_round_context_changed")

    token = await github_approval_service.github_read_token(scope)
    await _read_decision_head(scope, item, request.expected_head_sha, token)
    claim = await db.execute(update(GithubWorkItem).where(
        GithubWorkItem.id == item.id, GithubWorkItem.scope_id == scope.id,
        GithubWorkItem.dispatch_status == "escalated", GithubWorkItem.escalation_reason == REVIEW_LIMIT,
        GithubWorkItem.dispatch_nonce == item.dispatch_nonce, GithubWorkItem.pr_number == item.pr_number,
        GithubWorkItem.owner_slot_id == item.owner_slot_id,
        GithubWorkItem.active_scope_revision == item.active_scope_revision,
    ).values(updated_at=GithubWorkItem.updated_at).execution_options(synchronize_session=False))
    if await replayed():
        return {"status": "already_decided", "outcome": request.outcome}
    await db.refresh(item)
    state = _state(item)
    if (claim.rowcount != 1 or state.get("stop_head") != current.get("stop_head")
            or state.get("evidence") != current.get("evidence")
            or state.get("lease") != await _lease_identity(db, item)):
        raise ValueError("review_round_context_changed")
    await _assert_not_paused(db, item.id)
    await _read_decision_head(scope, item, request.expected_head_sha, token)
    from app.services.github_dispatch_service import ESCALATION_REASONS, github_dispatch_service

    count = len(_rounds(await _reviews(db, item), scope, item))
    stop_head = state["stop_head"]
    resume_status, reason = state["resume_status"], state["resume_reason"]
    if (resume_status not in _REVIEW_STATES
            or resume_status == "escalated" and reason not in ESCALATION_REASONS
            or resume_status != "escalated" and reason is not None):
        raise ValueError("review_round_context_changed")
    state["extended_limit"] = count + request.additional_rounds
    item.status_note = f"An operator allowed {request.additional_rounds} more review rounds. Existing approval gates apply."
    if resume_status == "escalated":
        github_dispatch_service._apply_escalation(item, reason, item.status_note, preserve_existing_reason=False)
    else:
        item.dispatch_status = resume_status
        item.escalation_reason = None
    item.recovery_escalated_at = (
        datetime.fromisoformat(state["resume_escalated_at"]) if state["resume_escalated_at"] else None
    )
    item.review_round_state = {key: value for key, value in state.items() if key not in {
        "stop_head", "evidence", "lease", "resume_status", "resume_reason", "resume_escalated_at",
    }}
    item.updated_at = datetime.utcnow()
    db.add(GithubMaintenanceEvent(operation_id=operation_id, work_item_id=item.id,
                                  outcome=request.outcome, request_sha256=fingerprint))
    await audit.record_event(
        db, event_kind="review_round_decision", source="github_review_round_service.decide",
        occurred_at=item.updated_at, actor=actor, scope_id=scope.id, item_id=item.id,
        action_outcome="applied", operation_id=operation_id, sanitized_reason=audit.sanitize_reason(request.reason),
        after_values={"head_sha": request.expected_head_sha, "stop_head_sha": stop_head,
                      "rounds": count, "outcome": request.outcome, "additional_rounds": request.additional_rounds},
    )
    await _assert_not_paused(db, item.id)
    body = item.status_note
    if request.additional_rounds == 1:
        body += " The review round limit is one round away."
    notices = await decision_notice(db, item, operation_id, body, {
        "head_sha": request.expected_head_sha, "stop_head_sha": stop_head,
        "round_count": count, "limit": state["extended_limit"],
    })
    await _assert_not_paused(db, item.id)
    await db.commit()
    await wake_review_notices(db, notices)
    return {"status": "decided", "outcome": request.outcome}
