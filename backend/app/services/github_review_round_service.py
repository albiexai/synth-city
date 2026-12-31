"""Count negative reviews by exact head and bind review-limit decisions to a stopped attempt."""
from datetime import datetime
import logging
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from mcp_shim.work_remaining_protocol import public_generation
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import literal, select, update

from app.models.database import (
    AgentTeamPreset, GithubHeadReview, GithubMaintenanceEvent, GithubRequiredCheckWatch,
    GithubRevisionReview, GithubWorkItem, GithubWorkspace, TeamGithubScope,
)
from app.models.schemas import DEFAULT_REVIEW_CAUSES, MailMessageCreate
from app.services import factory_audit_service as audit
from app.services.github_approval_service import GithubApprovalError, github_approval_service
from app.services.github_client import GithubClientResponseError, github_client
from app.services.github_end_stopped_item_service import _assert_not_paused
from app.services.maintenance_operations import digest

logger = logging.getLogger(__name__)
REVIEW_LIMIT = "review_rounds_exhausted"
_REVIEW_STATES = {"dispatched", "verifying", "ready_for_review", "awaiting_human_review", "escalated"}
_SECURITY_CAUSE = "unsafe change (security, data loss)"
_OUTCOME_FIELDS = {
    "allow_more": "additional_rounds", "accept_with_follow_up": "follow_up_issue", "split": "part_issue_numbers",
}
_IssueNumber = Annotated[int, Field(gt=0, le=2**31 - 1)]


class ReviewRoundDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    operation_id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,100}$")
    expected_dispatch_generation: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    reason: str = Field(min_length=1, max_length=240)
    outcome: Literal["allow_more", "accept_with_follow_up", "split"]
    additional_rounds: int | None = Field(default=None, ge=1)
    follow_up_issue: _IssueNumber | None = None
    part_issue_numbers: list[_IssueNumber] | None = Field(default=None, min_length=2, max_length=32)

    @model_validator(mode="after")
    def check_outcome(self):
        given = [name for name in _OUTCOME_FIELDS.values() if getattr(self, name) is not None]
        if given != [_OUTCOME_FIELDS[self.outcome]]:
            raise ValueError("Supply only the value that belongs to the selected outcome.")
        if len(set(self.part_issue_numbers or ())) != len(self.part_issue_numbers or ()):
            raise ValueError("Supply each part issue once.")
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
        model.summary, model.evidence_url, model.cause, model.cause_options, model.created_at, kind.label("kind"),
        model.reviewer_member_id,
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


def _finding_security(review):
    """"security", "unknown" or "not_security". Only a default cause chosen while the security cause was also
    offered says "not_security": a team's own causes, or a list without that cause, prove nothing."""
    if review["kind"] == "security" or review["cause"] == _SECURITY_CAUSE:
        return "security"
    if review["cause"] not in DEFAULT_REVIEW_CAUSES or _SECURITY_CAUSE not in (review["cause_options"] or ()):
        return "unknown"
    return "not_security"


def _security_acceptances(reviews):
    """The security acceptances that stand: of a security verdict kind, accepted and not replaced."""
    return [row for row in reviews if (row["kind"], row["verdict"], row["status"]) == ("security", "accepted", "active")]


def _acceptance_evidence(reviews):
    return [{"head_sha": row["head_sha"], "reviewer_member_id": row["reviewer_member_id"],
             "accepted_at": row["created_at"].isoformat()} for row in _security_acceptances(reviews)]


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
        security = _finding_security(review)
        findings[(review["evidence_url"], cause, summary, security)] = {
            "summary": summary, "url": url, "scope": finding_scope, "cause": cause, "security": security,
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
            "the recorded evidence to the authorized operator for a decision: allow further rounds, accept with a "
            "follow-up issue, split the item, or end it. A security or unknown finding refuses the follow-up until "
            "the current head has a newer security acceptance."
        )
        growth = evidence["growth_changed_lines"]
        body += f"\n\nChange in PR size since the first review: {growth if growth is not None else 'unknown'} lines."
        for round_ in evidence["rounds"]:
            body += f"\n\nHead `{round_['head_sha']}`"
            for finding in round_["findings"]:
                label = finding["scope"].replace("_", " ")
                cause = finding["cause"] or "cause unspecified"
                link = f" [Source review]({finding['url']})" if finding["url"] else ""
                security = finding.get("security", "unknown").replace("_", " ")
                body += f"\n- {label} ({cause}; {security}): {finding['summary']}{link}"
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
    state = dict(_state(item))  # a copy: a change in place would not be saved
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
    # Which verdict is newer is the order of recording under the item's lock, not the clock of the computer.
    # Each finding, of a head or a revision review, ends the stored security acceptance.
    if fact.verdict == "changes_required":
        state.pop("security_acceptance", None)
    elif stopped and source == "head" and fact.verdict == "accepted" and fact.review_kind == "security":
        state["security_acceptance"] = fact.id
    if fact.verdict != "changes_required":
        if stopped:
            state = {**state, "evidence": {**state["evidence"], "security_acceptances": _acceptance_evidence(reviews)}}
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
        "security_acceptances": _acceptance_evidence(reviews),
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


async def _require_open_issues(scope, item, numbers, token):
    for number in numbers:
        if number == item.issue_number:
            raise ValueError("review_round_issue_must_differ")
        try:
            issue = await github_client.get_issue(scope.repo_owner, scope.repo_name, number, token=token)
        except GithubClientResponseError:  # a pull request, or an answer for another issue
            issue = None
        if not issue or issue.get("state") != "open":
            raise ValueError("review_round_issue_not_open")


async def _security_acceptance(db, scope, item, reviews, head):
    """The acceptance that answers the security and unknown findings, or None when there is no such finding.

    It is for the whole of ``head`` and from a current independent reviewer. It is the one that ``record_review``
    stored: recorded during this stop, after each finding. Without a stored one the order is not clear: refuse.
    """
    from app.services.github_head_acceptance_service import current_reviewer

    blocking = [row for row in reviews if row["verdict"] == "changes_required" and row["status"] != "withdrawn"]
    if all(_finding_security(row) == "not_security" for row in blocking):
        return None
    recorded = _state(item).get("security_acceptance")
    for row in _security_acceptances(reviews):  # head reviews only, so the id is of one table
        if (row["id"] == recorded and row["head_sha"] == head
                and await current_reviewer(db, scope, item, row["reviewer_member_id"]) is not None):
            return row
    raise GithubApprovalError("review_round_security_finding_unresolved")


async def _split(db, item, scope, request, *, actor, token, lease, operation_id, fingerprint, before_commit,
                 replayed):
    """Record the parts and end the item with the existing end action, in that action's transaction."""
    from app.services.github_end_stopped_item_service import EndStoppedItemRequest, end_stopped_item

    parts = sorted(request.part_issue_numbers)
    await _require_open_issues(scope, item, parts, token)
    # The end action inspects the lease from here on and compares it under its lock.
    if await _lease_identity(db, item) != lease:
        # The same split can have ended the item and released the lease during the reads.
        if not await replayed():
            raise ValueError("review_round_context_changed")
        await _assert_not_paused(db, item.id)
        if before_commit is not None:
            await before_commit()
        return {"status": "already_decided", "outcome": request.outcome}
    listed = ", ".join(f"#{number}" for number in parts)

    async def record(now, stop_head):
        db.add(GithubMaintenanceEvent(operation_id=operation_id, work_item_id=item.id,
                                      outcome=request.outcome, request_sha256=fingerprint))
        reason = audit.sanitize_reason(request.reason)
        event = await audit.record_event(
            db, event_kind="review_round_decision", source="github_review_round_service.decide",
            occurred_at=now, actor=actor, scope_id=scope.id, item_id=item.id,
            action_outcome="applied", operation_id=operation_id, sanitized_reason=reason,
            after_values={"head_sha": request.expected_head_sha, "stop_head_sha": stop_head,
                          "rounds": len(_rounds(await _reviews(db, item), scope, item)),
                          "outcome": request.outcome, "status_note": listed},
        )
        item.attention_disposition = {
            "kind": "split", "reason": reason, "part_issue_numbers": parts, "audit_event_id": event.id}

    result = await end_stopped_item(db, item, scope, EndStoppedItemRequest(
        operation_id=request.operation_id, expected_dispatch_generation=request.expected_dispatch_generation,
        expected_scope_revision=item.active_scope_revision, outcome="ended",
        expected_head_sha=request.expected_head_sha, reason=request.reason,
    ), actor=actor, before_commit=before_commit, split=(f"Split into {listed}", parts, record))
    return {"status": "decided" if result["status"] == "ended" else "already_decided", "outcome": request.outcome}


async def decide(db, item, scope, request, *, actor, before_commit=None):
    """Read current GitHub evidence, then resolve the decision under the attempt lock.

    No transaction is open while GitHub is read, so the reads block no other writer. The write transaction
    checks the stored facts again. ``before_commit`` is the caller's authority check inside that transaction.
    """
    await _assert_not_paused(db, item.id)
    operation_id = f"review_round:{request.operation_id}"
    # Without the unset values: an "allow more" keeps the fingerprint it had before the other outcomes.
    fingerprint = digest([scope.id, item.id, item.created_at.isoformat(),
                          request.model_dump(mode="json", exclude_none=True)])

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
    lease = await _lease_identity(db, item)
    await db.commit()

    token = await github_approval_service.github_read_token(scope)
    await _read_decision_head(scope, item, request.expected_head_sha, token)
    if request.outcome == "split":
        return await _split(db, item, scope, request, actor=actor, token=token, lease=lease,
                            operation_id=operation_id, fingerprint=fingerprint, before_commit=before_commit,
                            replayed=replayed)
    if request.outcome == "accept_with_follow_up":
        await _require_open_issues(scope, item, [request.follow_up_issue], token)
    if before_commit is not None:
        await before_commit()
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
    from app.services.github_dispatch_service import ESCALATION_REASONS, github_dispatch_service

    reviews = await _reviews(db, item)
    acceptance = None
    if request.outcome == "accept_with_follow_up":
        if not any(row["head_sha"] == request.expected_head_sha and row["status"] != "withdrawn" for row in reviews):
            raise ValueError("review_round_head_not_reviewed")
        acceptance = await _security_acceptance(db, scope, item, reviews, request.expected_head_sha)
    count = len(_rounds(reviews, scope, item))
    stop_head = state["stop_head"]
    resume_status, reason = state["resume_status"], state["resume_reason"]
    if (resume_status not in _REVIEW_STATES
            or resume_status == "escalated" and reason not in ESCALATION_REASONS
            or resume_status != "escalated" and reason is not None):
        raise ValueError("review_round_context_changed")
    if request.outcome == "allow_more":
        state["extended_limit"] = count + request.additional_rounds
        item.status_note = f"An operator allowed {request.additional_rounds} more review rounds. Existing approval gates apply."
    else:
        state["extended_limit"] = max(count, state["evidence"]["limit"])  # no further round
        item.status_note = (f"An operator accepted the review findings with follow-up issue #{request.follow_up_issue}."
                            " A current independent acceptance of this head and the required checks still apply.")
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
        "security_acceptance",
    }}
    item.updated_at = datetime.utcnow()
    db.add(GithubMaintenanceEvent(operation_id=operation_id, work_item_id=item.id,
                                  outcome=request.outcome, request_sha256=fingerprint))
    await audit.record_event(
        db, event_kind="review_round_decision", source="github_review_round_service.decide",
        occurred_at=item.updated_at, actor=actor, scope_id=scope.id, item_id=item.id,
        action_outcome="applied", operation_id=operation_id, sanitized_reason=audit.sanitize_reason(request.reason),
        after_values={"head_sha": request.expected_head_sha, "stop_head_sha": stop_head,
                      "rounds": count, "outcome": request.outcome, "additional_rounds": request.additional_rounds,
                      "follow_up_issue": request.follow_up_issue,
                      **({"review_id": acceptance["id"], "reviewer_member_id": acceptance["reviewer_member_id"]}
                         if acceptance else {})},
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
