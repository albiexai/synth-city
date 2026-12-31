"""Count negative reviews by exact head and bind review-limit decisions to a stopped attempt."""
from datetime import datetime
import logging
import re
from typing import Literal
from urllib.parse import urlsplit

from mcp_shim.work_remaining_protocol import public_generation
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import literal, select, update

from app.models.database import (
    AgentTeamPreset, GithubHeadReview, GithubMaintenanceEvent, GithubRequiredCheckWatch,
    GithubRevisionReview, GithubWorkItem, GithubWorkspace, TeamGithubScope,
)
from app.models.schemas import MailMessageCreate, SplitWorkItemRequest
from app.services import factory_audit_service as audit
from app.services.github_approval_service import GithubApprovalError, github_approval_service
from app.services.github_client import github_client
from app.services.github_end_stopped_item_service import _assert_not_paused
from app.services.maintenance_operations import digest

logger = logging.getLogger(__name__)
REVIEW_LIMIT = "review_rounds_exhausted"
_REVIEW_STATES = {"dispatched", "verifying", "ready_for_review", "awaiting_human_review", "escalated"}
_SECURITY_CAUSE = "unsafe change (security, data loss)"


class ReviewRoundDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    operation_id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,100}$")
    expected_dispatch_generation: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    reason: str = Field(min_length=1, max_length=240)
    outcome: Literal["allow_more", "accept_with_follow_up", "split"]
    additional_rounds: int | None = Field(default=None, ge=1)
    follow_up_issue: int | None = Field(default=None, gt=0)
    part_issue_numbers: list[int] | None = Field(default=None, min_length=2, max_length=32)

    @model_validator(mode="after")
    def check_outcome(self):
        supplied = (self.additional_rounds, self.follow_up_issue, self.part_issue_numbers)
        selected = {"allow_more": 0, "accept_with_follow_up": 1, "split": 2}[self.outcome]
        if supplied[selected] is None or sum(value is not None for value in supplied) != 1:
            raise ValueError("Supply the additional rounds, follow-up issue or split parts for the selected decision.")
        if self.part_issue_numbers is not None and (
                any(number <= 0 for number in self.part_issue_numbers)
                or len(set(self.part_issue_numbers)) != len(self.part_issue_numbers)):
            raise ValueError("Supply distinct positive split issue numbers.")
        return self


def _generation(item):
    return public_generation(item.id, item.dispatch_nonce) if item.dispatch_nonce else None


def _state(item):
    state = item.review_round_state or {}
    return state if (state.get("generation"), state.get("pr_number")) == (_generation(item), item.pr_number) else {}


def round_evidence(item):
    """The evidence saved at the review stop, without attempt capabilities or private state."""
    return _state(item).get("evidence") if item.escalation_reason == REVIEW_LIMIT else None


def _columns(model, source, kind):
    return (
        literal(source).label("source"), model.id.label("id"), model.head_sha, model.verdict, model.status,
        model.summary, model.evidence_url, model.cause, model.created_at, model.reviewer_member_id, kind.label("kind"),
    )


async def _reviews(db, item):
    head = select(*_columns(GithubHeadReview, "head", GithubHeadReview.review_kind)).where(
        GithubHeadReview.work_item_id == item.id, GithubHeadReview.dispatch_nonce == item.dispatch_nonce,
        GithubHeadReview.pr_number == item.pr_number,
    )
    revision = select(*_columns(GithubRevisionReview, "revision", literal("general"))).join(
        GithubRequiredCheckWatch, GithubRequiredCheckWatch.id == GithubRevisionReview.watch_id,
    ).where(
        GithubRevisionReview.work_item_id == item.id, GithubRevisionReview.dispatch_nonce == item.dispatch_nonce,
        GithubRequiredCheckWatch.pr_number == item.pr_number,
    )
    return (await db.execute(head.union_all(revision).order_by("created_at", "source", "id"))).mappings().all()


def _security(review):
    return review["kind"] == "security" or (review["cause"] or "").casefold() == _SECURITY_CAUSE


def _rounds(reviews, scope, item):
    groups = {}
    for review in reviews:
        if review["verdict"] != "changes_required":
            continue
        finding_scope = {"acceptance not met": "acceptance", "code added in review": "review_added_code"}.get(
            (review["cause"] or "").casefold(), "unclassified",
        )
        fragment = urlsplit(review["evidence_url"]).fragment
        url = (f"https://github.com/{scope.repo_owner}/{scope.repo_name}/pull/{item.pr_number}#{fragment}"
               if re.fullmatch(r"pullrequestreview-[0-9]+", fragment) else None)
        findings = groups.setdefault(review["head_sha"], {})
        summary = audit.sanitize_text(review["summary"])
        findings[(review["evidence_url"], finding_scope, _security(review), summary)] = {
            "summary": summary,
            "url": url,
            "scope": finding_scope,
            "security": _security(review),
        }
    return [{"head_sha": head, "findings": list(findings.values())} for head, findings in groups.items()]


def _changed_lines(pull):
    additions, deletions = pull.get("additions"), pull.get("deletions")
    if all(type(value) is int and value >= 0 for value in (additions, deletions)):
        return additions + deletions
    return None


async def _notify(db, item, scope, evidence, *, stopped):
    from app.services.agent_mail_service import agent_mail_service
    from app.services.github_dispatch_service import github_dispatch_service

    leader_slot = await db.scalar(select(AgentTeamPreset.leader_slot_id).where(AgentTeamPreset.id == scope.preset_id))
    leader = await github_dispatch_service._slot_member(db, leader_slot) if leader_slot is not None else None
    owner = await github_dispatch_service._owner_member(db, item) if stopped else None
    recipients = {member.id for member in (leader, owner) if member is not None}
    count, limit = evidence["round_count"], evidence["limit"]
    subject = f"Review round {'decision needed' if stopped else 'limit approaching'} for issue #{item.issue_number}"
    pr = f"https://github.com/{scope.repo_owner}/{scope.repo_name}/pull/{item.pr_number}"
    body = f"[PR #{item.pr_number}]({pr}) has {count} distinct changes-required heads with an allowance of {limit}."
    if stopped:
        body += (
            "\n\nWork is stopped; the branch, PR and any existing workspace lease are retained. The Leader should bring "
            "the recorded evidence to the authorized operator for a decision. The choices are to allow "
            "a stated number of further rounds, accept with a linked follow-up issue, split the item, or end it. "
            "An unresolved security finding cannot be accepted with a follow-up."
        )
        growth = evidence["growth_changed_lines"]
        body += f"\n\nChange in PR size since the first review: {growth if growth is not None else 'unknown'} lines."
        for round_ in evidence["rounds"]:
            body += f"\n\nHead `{round_['head_sha']}`"
            for finding in round_["findings"]:
                label = finding["scope"].replace("_", " ")
                security = ", security" if finding["security"] else ""
                link = f" [Source review]({finding['url']})" if finding["url"] else ""
                body += f"\n- {label}{security}: {finding['summary']}{link}"
    notices = []
    for recipient in sorted(recipients):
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
        "dispatch_status", "escalation_reason", "review_round_state", "recovery_escalated_at", "attention_disposition",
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
        or row["head_sha"] != fact.head_sha for row in reviews
    )
    if stopped:
        changed = state["evidence"] != evidence
        item.review_round_state = {**state, "evidence": evidence}
        if changed and (item.attention_disposition or {}).get("kind") != "split":
            return await _notify(db, item, scope, evidence, stopped=True)
        return []
    if distinct and count > limit:
        from app.services.github_dispatch_service import github_dispatch_service

        state = {**state, "stop_head": fact.head_sha, "evidence": evidence,
                 "lease": await _lease_identity(db, item), "resume_status": item.dispatch_status,
                 "resume_reason": item.escalation_reason, "resume_escalated_at": (
                     item.recovery_escalated_at.isoformat() if item.recovery_escalated_at else None)}
        github_dispatch_service._apply_escalation(
            item, REVIEW_LIMIT, f"Review round limit exceeded ({count} distinct heads, allowance {limit}). Decision needed.",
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


async def _unresolved_security(db, scope, item, head):
    from app.services.github_head_acceptance_service import current_reviewer

    reviews = await _reviews(db, item)
    latest_negative = max((row["created_at"] for row in reviews
                           if row["verdict"] == "changes_required" and _security(row)), default=None)
    if latest_negative is None:
        return False
    for row in reviews:
        if (row["head_sha"] == head and row["kind"] == "security" and row["status"] == "active"
                and row["verdict"] == "accepted" and row["created_at"] > latest_negative
                and await current_reviewer(db, scope, item, row["reviewer_member_id"]) is not None):
            return False
    return True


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
            or _generation(item) != request.expected_dispatch_generation
            or current.get("stop_head") != request.expected_head_sha
            or (item.attention_disposition or {}).get("kind") == "split"):
        raise ValueError("review_round_context_changed")

    token = await github_approval_service.github_read_token(scope)
    await _read_decision_head(scope, item, request.expected_head_sha, token)
    references = (request.part_issue_numbers if request.outcome == "split" else
                  [request.follow_up_issue] if request.outcome == "accept_with_follow_up" else [])
    for number in references:
        if number == item.issue_number:
            raise ValueError("review_round_follow_up_must_differ")
        issue = await github_client.get_issue(scope.repo_owner, scope.repo_name, number, token=token)
        if (not isinstance(issue, dict) or issue.get("number") != number
                or issue.get("state") != "open" or "pull_request" in issue):
            raise ValueError("review_round_follow_up_not_open")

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
    if (claim.rowcount != 1 or state.get("stop_head") != request.expected_head_sha
            or state.get("evidence") != current.get("evidence")
            or (item.attention_disposition or {}).get("kind") == "split"
            or state.get("lease") != await _lease_identity(db, item)):
        raise ValueError("review_round_context_changed")
    await _assert_not_paused(db, item.id)
    await _read_decision_head(scope, item, request.expected_head_sha, token)
    if request.outcome == "accept_with_follow_up" and await _unresolved_security(
        db, scope, item, request.expected_head_sha,
    ):
        raise ValueError("review_round_security_finding_unresolved")

    count = state["evidence"]["round_count"]
    if request.outcome == "allow_more":
        state["extended_limit"] = count + request.additional_rounds
        item.status_note = f"An operator allowed {request.additional_rounds} more review rounds. Existing approval gates apply."
    elif request.outcome == "accept_with_follow_up":
        item.status_note = f"An operator accepted the review disposition with follow-up #{request.follow_up_issue}. Review and merge gates apply."
    else:
        item.status_note = "An operator split the review-stopped item."

    if request.outcome != "split":
        item.dispatch_status = state["resume_status"]
        item.escalation_reason = state["resume_reason"]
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
        after_values={"head_sha": request.expected_head_sha, "rounds": count, "outcome": request.outcome,
                      "additional_rounds": request.additional_rounds, "follow_up_issue": request.follow_up_issue},
    )
    await _assert_not_paused(db, item.id)
    if request.outcome == "split":
        from app.services.github_work_item_disposition_service import record_disposition

        await db.flush()  # The split disposition and decision ledger commit together.
        await record_disposition(db, scope_id=scope.id, work_item_id=item.id, actor=actor,
            request=SplitWorkItemRequest(kind="split", part_issue_numbers=request.part_issue_numbers,
                                         reason=request.reason), review_limit_split=True)
    else:
        await db.commit()
    return {"status": "decided", "outcome": request.outcome}
