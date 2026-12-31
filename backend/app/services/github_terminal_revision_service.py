"""Finish terminal attempt revisions. Maintenance never grants new authority."""
from datetime import datetime
import hashlib
import json

from sqlalchemy import String, cast, exists, func, inspect, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.api_model import format_utc_time
from app.models.database import (
    AgentTeamSlot, FactoryAuditEvent, GithubAttemptScopeRevision, GithubMaintenanceEvent, GithubWorkItem, TeamGithubScope,
)
from app.services import factory_audit_service as audit
from app.utils.json_columns import same_value

TERMINAL_ITEMS = ("merged", "completed", "closed", "cancelled", "withdrawn")
TERMINAL_REVISIONS = ("completed", "cancelled", "rejected", "exhausted", "expired", "superseded")
REPORT_LIMIT = 100


class TerminalRevisionContextChanged(ValueError):
    """The terminal transition no longer owns its captured attempt."""


def _same(column, value):
    return same_value(column, value)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _values(row):
    return {column.name: getattr(row, column.name) for column in row.__table__.columns}


def _current(item, revision):
    return item.dispatch_nonce == revision.dispatch_nonce and item.active_scope_revision == revision.revision


def _outcome(item, revision):
    return "completed" if _current(item, revision) and revision.status in {"active", "submitted"} else "superseded"


async def lock_terminal_transition(db, item, *also):
    """Hold the item writer with the original attempt identity before terminal facts.

    ``also`` names more fields that must still have the value that the caller read.
    """
    conditions = [GithubWorkItem.id == item.id]
    state = inspect(item)
    for name in ("scope_id", "created_at", "dispatch_status", "dispatch_nonce", "launch_id",
                 "owner_slot_id", "active_scope_revision", "pr_number", "dispatch_head_ref", *also):
        history = state.attrs[name].history
        # An unloaded nullable field has no previous value in ORM history.
        # Its first local assignment may claim only a persisted NULL value.
        if history.deleted:
            original = history.deleted[0]
        elif history.added:
            original = None
        else:
            original = getattr(item, name)
        same = _same(getattr(GithubWorkItem, name), original)
        if name == "created_at" and original is not None and original.microsecond == 0:
            # An old SQLite row can store a whole second without a fraction. There, only the text matches.
            same |= cast(GithubWorkItem.created_at, String) == original.isoformat(" ")
        conditions.append(same)
    with db.no_autoflush:
        claim = await db.execute(update(GithubWorkItem).where(*conditions)
            .values(updated_at=GithubWorkItem.updated_at).execution_options(synchronize_session=False))
    if claim.rowcount != 1:
        raise TerminalRevisionContextChanged("terminal_revision_context_changed")


async def complete_current_revision(db, item, *, source, terminal_status):
    """End only this attempt's current revision in the caller's terminal transaction."""
    await db.flush()
    revision = await db.scalar(select(GithubAttemptScopeRevision).where(
        GithubAttemptScopeRevision.work_item_id == item.id,
        GithubAttemptScopeRevision.dispatch_nonce == item.dispatch_nonce,
        GithubAttemptScopeRevision.revision == item.active_scope_revision,
        GithubAttemptScopeRevision.status.not_in(TERMINAL_REVISIONS),
    ).execution_options(populate_existing=True))
    if revision is None:
        return
    outcome = _outcome(item, revision)
    now = datetime.utcnow()
    statement = update(GithubAttemptScopeRevision).where(
        GithubAttemptScopeRevision.id == revision.id,
        GithubAttemptScopeRevision.status == revision.status,
        exists().where(
            GithubWorkItem.id == item.id, GithubWorkItem.dispatch_status == terminal_status,
            _same(GithubWorkItem.dispatch_nonce, item.dispatch_nonce),
            GithubWorkItem.active_scope_revision == revision.revision,
            _same(GithubWorkItem.launch_id, item.launch_id),
        ),
    ).execution_options(synchronize_session=False)
    if outcome == "completed":
        statement = statement.values(status="completed", completed_at=now)
    else:
        statement = statement.values(status="superseded", cancelled_at=now,
            cancellation_reason="The work item reached a terminal state.")
    claim = await db.execute(statement)
    if claim.rowcount != 1:
        raise TerminalRevisionContextChanged("terminal_revision_context_changed")
    await audit.record_revision_outcome(db, item_id=item.id, revision_id=revision.id, status=outcome, source=source)
    await db.refresh(revision)


async def supersede_stale_revisions_at_upgrade(db: AsyncSession) -> None:
    """Repair legacy revisions and record outcomes in the same startup transaction."""
    reason = "item_terminal_at_upgrade"
    # The automatic repair covers the item outcomes specified for this upgrade.
    terminal_item_ids = select(GithubWorkItem.id).where(
        GithubWorkItem.dispatch_status.in_(("merged", "completed", "cancelled")),
    )
    # Claim only still-eligible rows in the write itself. A second startup
    # sees the committed terminal revisions and writes no duplicate outcomes.
    repaired = await db.execute(
        update(GithubAttemptScopeRevision)
        .where(
            GithubAttemptScopeRevision.work_item_id.in_(terminal_item_ids),
            GithubAttemptScopeRevision.status.in_(("active", "submitted", "escalated")),
        )
        .values(status="superseded", cancelled_at=datetime.utcnow(), cancellation_reason=reason)
        .returning(GithubAttemptScopeRevision.id, GithubAttemptScopeRevision.work_item_id)
    )
    actor = audit.derive_actor(actor_kind="system")
    for revision_id, item_id in repaired.tuples():
        await audit.record_revision_outcome(
            db, item_id=item_id, revision_id=revision_id, status="superseded",
            source="database.init_db", actor=actor, sanitized_reason=reason,
        )


async def terminal_revision_report(db, preset_id):
    """Read bounded inconsistent rows. Return no nonce, lease or private configuration."""
    rows = (await db.execute(select(GithubWorkItem, GithubAttemptScopeRevision, TeamGithubScope)
        .join(GithubAttemptScopeRevision, GithubAttemptScopeRevision.work_item_id == GithubWorkItem.id)
        .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
        .where(TeamGithubScope.preset_id == preset_id, GithubWorkItem.dispatch_status.in_(TERMINAL_ITEMS),
               GithubAttemptScopeRevision.status.not_in(TERMINAL_REVISIONS))
        .order_by(GithubWorkItem.id, GithubAttemptScopeRevision.id).limit(REPORT_LIMIT + 1)
        .execution_options(populate_existing=True))).all()
    return {"revisions": [{"work_item_id": item.id, "issue_number": item.issue_number,
        "dispatch_status": item.dispatch_status, "revision_id": revision.id, "revision": revision.revision,
        "revision_status": revision.status, "current_attempt": _current(item, revision),
        "proposed_status": _outcome(item, revision),
        "context_sha256": _digest([_values(item), _values(revision), _values(scope)])}
        for item, revision, scope in rows[:REPORT_LIMIT]], "truncated": len(rows) > REPORT_LIMIT,
        "updated_at": format_utc_time(datetime.utcnow()),
        "limits": "Read-only report. Reconcile one inspected row explicitly. No retry, lease, approval, merge or delivery authority."}


async def reconcile_terminal_revision(db, item, revision_id, expected_context, operation_id, reason, *, actor=None):
    """Apply one operator decision after a full context check under the item writer."""
    item_id = item.id
    operation = f"terminal_revision_reconcile:{operation_id}"
    request_digest = _digest([item_id, revision_id, expected_context, reason])
    old = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.operation_id == operation))
    if old is not None:
        if old.item_id != item_id or old.revision_id != revision_id or old.correlation_id != request_digest:
            raise ValueError("terminal_revision_replay_conflict")
        return {"status": "already_reconciled", "revision_id": revision_id}
    await lock_terminal_transition(db, item)
    await db.refresh(item)
    revision = await db.get(GithubAttemptScopeRevision, revision_id, populate_existing=True)
    scope = await db.get(TeamGithubScope, item.scope_id, populate_existing=True)
    if (revision is None or scope is None or revision.work_item_id != item_id
            or item.dispatch_status not in TERMINAL_ITEMS or revision.status in TERMINAL_REVISIONS
            or _digest([_values(item), _values(revision), _values(scope)]) != expected_context):
        raise ValueError("terminal_revision_context_changed")
    before = revision.status
    outcome = _outcome(item, revision)
    revision.status = outcome
    if outcome == "completed":
        revision.completed_at = datetime.utcnow()
    else:
        revision.cancelled_at = datetime.utcnow()
        revision.cancellation_reason = "The operator reconciled a revision on a terminal work item."
    # The existing maintenance table gives the request a global unique key.
    # A concurrent use of this key rolls back both the revision and its audit.
    db.add(GithubMaintenanceEvent(operation_id=operation, work_item_id=item_id,
        outcome="terminal_revision_reconciled", request_sha256=request_digest))
    await audit.record_revision_outcome(db, item_id=item_id, revision_id=revision.id, status=outcome,
        source="factory_maintenance.reconcile_terminal_revision", actor=actor or audit.derive_actor(actor_kind="operator"),
        operation_id=operation, correlation_id=request_digest, before_values={"status": before},
        sanitized_reason=audit.sanitize_reason(reason))
    await db.commit()
    return {"status": "reconciled", "revision_id": revision_id, "revision_status": outcome}


async def _submitted_review_revision(db, context, head_sha):
    from app.services.github_approval_service import GithubApprovalError, github_approval_service as approval
    revision = await db.scalar(select(GithubAttemptScopeRevision).where(
        GithubAttemptScopeRevision.work_item_id == context['id'],
        GithubAttemptScopeRevision.dispatch_nonce == context['dispatch_nonce'],
        GithubAttemptScopeRevision.revision == context['active_scope_revision'],
        GithubAttemptScopeRevision.status == 'submitted',
        GithubAttemptScopeRevision.phase == 'implementation',
        GithubAttemptScopeRevision.owner_member_id == context['owner_member_id'],
        GithubAttemptScopeRevision.owner_slot_id == context['owner_slot_id'],
        GithubAttemptScopeRevision.submitted_head_sha == head_sha,
        GithubAttemptScopeRevision.expected_workspace_id == context['workspace_id'],
        GithubAttemptScopeRevision.expected_lease_token_hash == approval.lease_token_hash(context['lease_token']),
    ).execution_options(populate_existing=True))
    if revision is None:
        raise GithubApprovalError('submitted_revision_required')
    context['review_revision'] = _values(revision)
    return revision


async def _bind_submitted_review_approval(db, context, revision):
    from app.services.github_approval_service import GithubApprovalError
    context['review_approval'] = dict(id=revision.approval_request_id, work_item_id=revision.work_item_id,
        scope_revision_id=revision.id, request_kind='continuation', dispatch_nonce=revision.dispatch_nonce,
        owner_member_id=revision.owner_member_id, status='approved')
    if revision.acknowledged_at is None or not await db.scalar(select(_review_approval_exists(context))):
        raise GithubApprovalError('submitted_revision_required')


async def _review_context(db, item, *, revision_number, dispatch_nonce, head_sha, reviewer_member_id,
                          actor=None, recording=False, require_current_role=False):
    """Bind a disposition to current independent assignment and source."""
    import re
    from app.models.database import GithubRequiredCheckWatch
    from app.services.github_approval_service import github_approval_service as approval, GithubApprovalError, reviewer_role_matches
    from app.services.github_ci_watch_service import github_ci_watch_service as watches, _digest as policy_digest
    from app.services.factory_delivery_policy import effective_policy
    scope = await db.get(TeamGithubScope, item.scope_id)
    capture = approval.revision_review_attempt_context if recording else approval.healthy_scope_context
    context, owner, leader, _workspace = await capture(db, item, scope)
    await approval.bind_actor_session(db, context, actor)
    if (dispatch_nonce != context['dispatch_nonce'] or revision_number != context['active_scope_revision']
            or not isinstance(head_sha, str) or not re.fullmatch(r'[0-9a-f]{40}', head_sha)):
        raise GithubApprovalError('stale_revision_review')
    revision = await _submitted_review_revision(db, context, head_sha)
    if recording:
        await _bind_submitted_review_approval(db, context, revision)
    watch = await db.scalar(select(GithubRequiredCheckWatch).where(
        GithubRequiredCheckWatch.work_item_id == item.id,
        GithubRequiredCheckWatch.dispatch_nonce == dispatch_nonce,
        GithubRequiredCheckWatch.scope_revision == revision_number,
        GithubRequiredCheckWatch.head_sha == head_sha))
    if (not watch or watch.pr_number != context['pr_number'] or watch.owner_slot_id != owner.team_slot_id
            or watch.reviewer_member_id != reviewer_member_id or reviewer_member_id in (owner.id, leader.id)
            or watch.policy_digest != policy_digest(effective_policy(item, scope))):
        raise GithubApprovalError('current_independent_reviewer_required', status_code=403)
    try:
        await watches._reviewer(db, context, reviewer_member_id)
    except ValueError as exc:
        raise GithubApprovalError('current_independent_reviewer_required', status_code=403) from exc
    from app.models.database import MailTeamMember
    reviewer = await db.get(MailTeamMember, reviewer_member_id)
    context['check_reviewer_role'] = recording or require_current_role
    if context['check_reviewer_role'] and not await db.scalar(select(AgentTeamSlot.id).where(
            AgentTeamSlot.id == reviewer.team_slot_id, reviewer_role_matches(scope.verifier_roles))):
        raise GithubApprovalError('current_independent_reviewer_required', status_code=403)
    context['reviewer_binding'] = (reviewer.id, reviewer.team_slot_id)
    context['review_watch'] = _values(watch)
    context['review_pull'] = await _read_review_head(scope, context, head_sha)
    await _claim_review_context(db, context)
    return context, revision, watch, leader


async def _read_review_head(scope, context, head_sha):
    from app.services.github_approval_service import github_approval_service as approval, GithubApprovalError
    from app.services.github_client import github_client
    pull = await github_client.get_pull(scope.repo_owner, scope.repo_name, context['pr_number'],
        token=await approval.github_read_token(scope))
    head, base = pull.get('head') or {}, pull.get('base') or {}
    if (pull.get('number') != context['pr_number'] or pull.get('state') != 'open' or pull.get('merged_at')
            or head.get('sha') != head_sha or head.get('ref') != context['dispatch_head_ref']
            or (head.get('repo') or {}).get('full_name') != f"{scope.repo_owner}/{scope.repo_name}"
            or not approval.base_ref_matches(base.get('ref'), context['dispatch_base_ref'])):
        raise GithubApprovalError('revision_review_head_changed')
    return pull


def _review_approval_exists(context):
    from app.models.database import GithubApprovalRequest
    return exists(select(GithubApprovalRequest.id).where(*(
        _same(getattr(GithubApprovalRequest, key), value) for key, value in context['review_approval'].items())))


def _review_conditions(context):
    from sqlalchemy import and_, or_
    from sqlalchemy.orm import aliased
    from app.models.database import MailTeamMember, GithubRequiredCheckWatch
    from app.services.github_approval_service import github_approval_service as approval, reviewer_role_matches
    member, newer = aliased(MailTeamMember), aliased(MailTeamMember)
    reviewer, slot = context['reviewer_binding']
    roles = context['scope']['verifier_roles'] if context.get('check_reviewer_role') else None
    conditions = [*approval.healthy_scope_conditions(context),
        exists(select(member.id).join(AgentTeamSlot, AgentTeamSlot.id == member.team_slot_id).where(
            member.id == reviewer, member.team_slot_id == slot, member.team_preset_id == context['team_id'],
            member.participant_kind == 'team_slot', AgentTeamSlot.preset_id == context['team_id'],
            AgentTeamSlot.enabled.is_(True), reviewer_role_matches(roles),
            ~exists(select(newer.id).where(newer.team_slot_id == slot,
                or_(newer.updated_at > member.updated_at,
                    and_(newer.updated_at == member.updated_at, newer.id > member.id)))))),
        exists(select(GithubRequiredCheckWatch.id).where(*(
            _same(getattr(GithubRequiredCheckWatch, key), value)
            for key, value in context['review_watch'].items())))]
    if 'review_revision' in context:
        conditions.append(exists(select(GithubAttemptScopeRevision.id).where(*(
            _same(getattr(GithubAttemptScopeRevision, key), value)
            for key, value in context['review_revision'].items()))))
    if 'review_approval' in context:
        conditions.append(_review_approval_exists(context))
    return conditions


async def read_current_named_review_attempt(db, context, watch, reviewer_slot_id):
    """Return the authorized attempt with its review authority checked in the same read."""
    from app.services.github_approval_service import GithubApprovalError
    from app.services.github_coordination_service import hold_code

    if context['dispatch_status'] == 'escalated':
        revision = await _submitted_review_revision(db, context, watch.head_sha)
        await _bind_submitted_review_approval(db, context, revision)
    context['check_reviewer_role'] = True
    context['reviewer_binding'] = (watch.reviewer_member_id, reviewer_slot_id)
    context['review_watch'] = {key: getattr(watch, key) for key in (
        'id', 'work_item_id', 'dispatch_nonce', 'scope_revision', 'pr_number', 'head_sha',
        'owner_slot_id', 'reviewer_member_id', 'policy_digest',
    )}
    item = await db.scalar(select(GithubWorkItem).where(*_review_conditions(context))
        .execution_options(populate_existing=True))
    if item is None or hold_code():
        raise GithubApprovalError('stale_revision_review')
    return item


async def _claim_review_context(db, context):
    from app.services.github_approval_service import github_approval_service as approval, GithubApprovalError
    from app.services.github_coordination_service import hold_code
    await approval.require_bound_actor_session(db, context)
    result = await db.execute(update(GithubWorkItem).where(*_review_conditions(context))
        .values(updated_at=GithubWorkItem.updated_at).execution_options(synchronize_session=False))
    if result.rowcount != 1 or hold_code():
        await db.rollback()
        raise GithubApprovalError('stale_revision_review')


async def record_revision_review(db, item, *, revision_number, dispatch_nonce, head_sha,
                                 reviewer_member_id, verdict, summary, evidence_url, actor=None,
                                 cause=None, corrections=None):
    from urllib.parse import urlsplit
    import httpx
    from app.models.database import GithubRevisionReview
    from app.services.github_approval_service import GithubApprovalError, github_approval_service as approval
    from app.services.github_app_auth_service import GithubAppAuthError
    from app.services.github_client import GithubClientResponseError
    from app.services.github_head_acceptance_service import evidence_refusal, review_link_prefix
    from app.services.github_review_causes import (
        attach_review_corrections, snapshot_review_causes, validate_review_cause_request,
    )
    from app.services.github_review_round_service import record_review, wake_review_notices

    if verdict not in {'changes_required', 'accepted'} or not summary.strip():
        raise GithubApprovalError('structured_review_required', status_code=400)
    validate_review_cause_request(verdict, cause, corrections)
    scope = await db.get(TeamGithubScope, item.scope_id)
    url = urlsplit(evidence_url)
    if (url.scheme != 'https' or url.netloc != 'github.com' or url.username or url.password
            or url.path != f'/{scope.repo_owner}/{scope.repo_name}/pull/{item.pr_number}'
            or not url.fragment.startswith('pullrequestreview-')):
        # Only a caller who could record this verdict with a good link learns the form of the link.
        try:
            context, *_ = await _review_context(db, item, revision_number=revision_number,
                dispatch_nonce=dispatch_nonce, head_sha=head_sha, reviewer_member_id=reviewer_member_id,
                actor=actor, recording=True)
        except (ValueError, httpx.HTTPError, GithubClientResponseError, GithubAppAuthError):
            raise evidence_refusal() from None
        raise evidence_refusal(review_link_prefix(scope, context['pr_number']))
    context, revision, watch, _ = await _review_context(db, item, revision_number=revision_number,
        dispatch_nonce=dispatch_nonce, head_sha=head_sha, reviewer_member_id=reviewer_member_id, actor=actor,
        recording=True)
    active = list((await db.scalars(select(GithubRevisionReview).where(
        GithubRevisionReview.revision_id == revision.id, GithubRevisionReview.status == 'active'))).all())
    for row in active:
        if (row.reviewer_member_id == reviewer_member_id and row.head_sha == head_sha and row.verdict == verdict
                and row.summary == summary.strip() and row.evidence_url == evidence_url and row.cause == cause):
            if corrections:
                await attach_review_corrections(db, item, head_sha, corrections)
                await _claim_review_context(db, context)
                await db.commit()
            return row
    cause_options = await snapshot_review_causes(db, scope, verdict, cause)
    await attach_review_corrections(db, item, head_sha, corrections)
    for row in active:
        row.status, row.ended_at = 'superseded', datetime.utcnow()
    fact = GithubRevisionReview(work_item_id=item.id, revision_id=revision.id, watch_id=watch.id,
        dispatch_nonce=dispatch_nonce, head_sha=head_sha, reviewer_member_id=reviewer_member_id,
        expected_lease_token_hash=approval.lease_token_hash(context['lease_token']), verdict=verdict,
        summary=summary.strip(), evidence_url=evidence_url, cause=cause, cause_options=cause_options)
    db.add(fact)
    await db.flush()
    await _review_audit(db, item, revision, fact, 'recorded', actor, reviewer_member_id)
    await _claim_review_context(db, context)
    try:
        notices = await record_review(db, item, scope, fact, context['review_pull'], source="revision")
    except GithubApprovalError:
        await db.rollback()
        raise
    await db.commit()
    await wake_review_notices(db, notices)
    if notices:
        await db.refresh(fact)
    return fact


async def withdraw_revision_review(db, item, *, review_id, reviewer_member_id, dispatch_nonce, actor=None):
    from app.models.database import GithubRevisionReview
    from app.services.github_approval_service import GithubApprovalError
    fact = await db.get(GithubRevisionReview, review_id, populate_existing=True)
    if (not fact or fact.work_item_id != item.id or fact.reviewer_member_id != reviewer_member_id
            or fact.dispatch_nonce != dispatch_nonce or item.dispatch_nonce != dispatch_nonce):
        raise GithubApprovalError('review_disposition_not_owned', status_code=403)
    context, revision, _, _ = await _review_context(db, item, revision_number=item.active_scope_revision,
        dispatch_nonce=dispatch_nonce, head_sha=fact.head_sha, reviewer_member_id=reviewer_member_id, actor=actor)
    if fact.status == 'withdrawn':
        return fact
    result = await db.execute(update(GithubRevisionReview).where(
        GithubRevisionReview.id == fact.id, GithubRevisionReview.status == 'active')
        .values(status='withdrawn', ended_at=datetime.utcnow()).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        await db.rollback()
        raise GithubApprovalError('review_disposition_not_active')
    await _review_audit(db, item, revision, fact, 'withdrawn', actor, reviewer_member_id)
    await _claim_review_context(db, context)
    await db.commit()
    await db.refresh(fact)
    return fact


async def end_submitted_revision(db, item, *, review_id, leader_member_id, dispatch_nonce, reason, actor=None):
    from app.models.database import GithubRevisionReview
    from app.services.github_approval_service import (
        GithubApprovalError,
        github_approval_service as approval,
    )
    fact = await db.get(GithubRevisionReview, review_id, populate_existing=True)
    if (not fact or fact.work_item_id != item.id or fact.dispatch_nonce != dispatch_nonce
            or fact.verdict != 'changes_required' or not reason.strip()):
        raise GithubApprovalError('current_negative_review_required')
    if fact.status == 'consumed':
        scope = await db.get(TeamGithubScope, item.scope_id)
        capped = item.dispatch_status == 'escalated' and item.escalation_reason == 'amendment_budget_exhausted'
        context, _, leader, _ = await approval.healthy_scope_context(db, item, scope, allow_recovery=capped)
        await approval.bind_actor_session(db, context, actor)
        revision = await db.get(GithubAttemptScopeRevision, fact.revision_id, populate_existing=True)
        if (leader.id != leader_member_id or fact.settled_by_member_id != leader.id
                or fact.settlement_reason != reason.strip() or item.dispatch_nonce != dispatch_nonce
                or fact.expected_lease_token_hash != approval.lease_token_hash(context['lease_token'])
                or not revision or revision.status != 'superseded' or not revision.completed_at):
            raise GithubApprovalError('current_leader_and_review_required', status_code=403)
        if context['dispatch_status'] == 'escalated':
            if (item.escalation_reason != 'amendment_budget_exhausted'
                    or revision.revision != context['active_scope_revision']):
                raise GithubApprovalError('current_leader_and_review_required', status_code=403)
            context['escalation_reason'] = 'amendment_budget_exhausted'
        await approval.claim_healthy_scope_context(db, context)
        return revision
    if fact.status != 'active':
        raise GithubApprovalError('current_negative_review_required')
    fact_values = _values(fact)
    context, revision, _, leader = await _review_context(db, item, revision_number=item.active_scope_revision,
        dispatch_nonce=dispatch_nonce, head_sha=fact.head_sha, reviewer_member_id=fact.reviewer_member_id, actor=actor)
    if (leader.id != leader_member_id or fact.revision_id != revision.id
            or fact.watch_id != context['review_watch']['id']
            or fact.expected_lease_token_hash != approval.lease_token_hash(context['lease_token'])):
        raise GithubApprovalError('current_leader_and_review_required', status_code=403)
    scope = await db.get(TeamGithubScope, item.scope_id)
    await _read_review_head(scope, context, fact.head_sha)
    await _claim_review_context(db, context)
    # Both revision origins need another bounded route after a negative disposition.
    # Read the amendment limits under the existing attempt writer.
    await db.refresh(scope, attribute_names=("max_scope_amendments", "max_scope_amendment_requests"),
                     with_for_update=True)
    approved_count, request_count = (await db.execute(select(
        func.count(GithubAttemptScopeRevision.approved_at), func.count(),
    ).select_from(GithubAttemptScopeRevision).where(
        GithubAttemptScopeRevision.work_item_id == item.id,
        GithubAttemptScopeRevision.dispatch_nonce == context['dispatch_nonce'],
        GithubAttemptScopeRevision.origin_kind == 'scope_amendment',
    ))).one()
    capped = approved_count >= scope.max_scope_amendments or request_count >= scope.max_scope_amendment_requests
    consumed = await db.execute(update(GithubRevisionReview).where(*(
        _same(getattr(GithubRevisionReview, key), value) for key, value in fact_values.items()))
        .values(status='consumed', ended_at=datetime.utcnow(), settled_by_member_id=leader_member_id,
                settlement_reason=reason.strip()).execution_options(synchronize_session=False))
    if consumed.rowcount != 1:
        await db.rollback()
        raise GithubApprovalError('stale_revision_review')
    await db.execute(update(GithubAttemptScopeRevision).where(GithubAttemptScopeRevision.id == revision.id)
        .values(status='superseded', completed_at=datetime.utcnow()).execution_options(synchronize_session=False))
    stopped = update(GithubWorkItem).where(GithubWorkItem.id == item.id).values(ack_received_at=None)
    if capped:
        now = datetime.utcnow()
        stopped = stopped.values(dispatch_status='escalated', escalation_reason='amendment_budget_exhausted',
            updated_at=now, recovery_escalated_at=now,
            status_note='The Leader settled changes required after the attempt reached an amendment limit. '
                        'The owner can request a bounded continuation within the remaining budgets.')
        context.update(dispatch_status='escalated', escalation_reason='amendment_budget_exhausted')
    else:
        stopped = stopped.values(dispatch_status='dispatched', escalation_reason=None,
            status_note='Submitted revision ended after current independent CHANGES REQUIRED and Leader settlement. '
                        'Source work is stopped. A fresh bounded amendment, approval and owner acknowledgement are required.')
        context['dispatch_status'] = 'dispatched'
    await db.execute(stopped.execution_options(synchronize_session=False))
    context['ack_received_at'] = None
    context['review_revision']['status'] = 'superseded'
    # The completion timestamp is part of the exact revision fence.
    await db.refresh(revision)
    context['review_revision'] = _values(revision)
    await _review_audit(db, item, revision, fact, 'settled', actor, leader_member_id, reason=reason.strip())
    await _claim_review_context(db, context)
    await db.commit()
    await db.refresh(item)
    return revision


async def settle_accepted_revision(db, item, *, review_id, leader_member_id, dispatch_nonce, reason, actor=None):
    """Complete a submitted revision from an independent accepted review. It grants no readiness or merge."""
    from app.models.database import GithubApprovalRequest, GithubRevisionReview
    from app.services.factory_delivery_policy import effective_policy
    from app.services.github_approval_service import GithubApprovalError, github_approval_service as approval
    from app.services.github_ci_watch_service import check_matrix
    from app.services.github_check_observation import GithubCheckObservationError
    from app.services.github_client import github_client
    fact = await db.get(GithubRevisionReview, review_id, populate_existing=True)
    if (not fact or fact.work_item_id != item.id or fact.dispatch_nonce != dispatch_nonce
            or fact.verdict != 'accepted' or not reason.strip()):
        raise GithubApprovalError('current_accepted_review_required')
    scope = await db.get(TeamGithubScope, item.scope_id)
    if fact.status == 'consumed':
        context, _, leader, _ = await approval.healthy_scope_context(db, item, scope)
        await approval.bind_actor_session(db, context, actor)
        revision = await db.get(GithubAttemptScopeRevision, fact.revision_id, populate_existing=True)
        if (leader.id != leader_member_id or fact.settled_by_member_id != leader.id
                or fact.settlement_reason != reason.strip() or item.dispatch_nonce != dispatch_nonce
                or fact.expected_lease_token_hash != approval.lease_token_hash(context['lease_token'])
                or not revision or revision.status != 'completed' or not revision.completed_at):
            raise GithubApprovalError('current_leader_and_review_required', status_code=403)
        await approval.claim_healthy_scope_context(db, context)
        return revision
    if fact.status != 'active':
        raise GithubApprovalError('current_accepted_review_required')
    fact_values = _values(fact)
    context, revision, watch, leader = await _review_context(db, item, revision_number=item.active_scope_revision,
        dispatch_nonce=dispatch_nonce, head_sha=fact.head_sha, reviewer_member_id=fact.reviewer_member_id,
        actor=actor, require_current_role=True)
    if (leader.id != leader_member_id or leader.id == revision.owner_member_id or fact.revision_id != revision.id
            or fact.watch_id != watch.id
            or fact.expected_lease_token_hash != approval.lease_token_hash(context['lease_token'])):
        raise GithubApprovalError('current_leader_and_review_required', status_code=403)
    if await db.scalar(select(GithubRevisionReview.id).where(
            GithubRevisionReview.revision_id == revision.id, GithubRevisionReview.status == 'active',
            GithubRevisionReview.verdict == 'changes_required').limit(1)):
        raise GithubApprovalError('unresolved_negative_review')
    if await db.scalar(select(GithubApprovalRequest.id).where(
            GithubApprovalRequest.work_item_id == item.id, GithubApprovalRequest.status == 'pending').limit(1)):
        raise GithubApprovalError('pending_approval_blocks_settlement')
    policy = effective_policy(item, scope)
    # The contract is GitHub Actions provenance. A policy naming another app must never settle, even when its
    # digest matches the watch and the runs match that app.
    if not policy.required_checks or any(required.app_slug != 'github-actions' for required in policy.required_checks):
        raise GithubApprovalError('required_checks_not_successful')
    try:
        checks = await github_client.list_check_runs_for_ref(scope.repo_owner, scope.repo_name, fact.head_sha,
            token=await approval.github_read_token(scope))
    except GithubCheckObservationError as exc:
        # Checks that GitHub reports inconsistently (#1007) are unavailable, not failed. Nothing has been written, so
        # the attempt stays as it was and the Leader settles again once the checks read consistently. The code is
        # the observation's own fixed reason; nothing GitHub sent is repeated.
        raise GithubApprovalError(f'checks_not_observable:{exc}', status_code=409) from exc
    if any(row['result'] != 'success' for row in check_matrix(policy, checks, fact.head_sha)):
        raise GithubApprovalError('required_checks_not_successful')
    # The check read awaited, so the head and the whole authority are read and claimed again before the write.
    await _read_review_head(scope, context, fact.head_sha)
    await _claim_review_context(db, context)
    consumed = await db.execute(update(GithubRevisionReview).where(*(
        _same(getattr(GithubRevisionReview, key), value) for key, value in fact_values.items()))
        .values(status='consumed', ended_at=datetime.utcnow(), settled_by_member_id=leader_member_id,
                settlement_reason=reason.strip()).execution_options(synchronize_session=False))
    if consumed.rowcount != 1:
        await db.rollback()
        raise GithubApprovalError('stale_revision_review')
    completed = await db.execute(update(GithubAttemptScopeRevision).where(
        GithubAttemptScopeRevision.id == revision.id, GithubAttemptScopeRevision.status == 'submitted')
        .values(status='completed', completed_at=datetime.utcnow()).execution_options(synchronize_session=False))
    if completed.rowcount != 1:
        await db.rollback()
        raise GithubApprovalError('stale_revision_review')
    await db.refresh(revision)
    context['review_revision'] = _values(revision)
    await _review_audit(db, item, revision, fact, 'settled', actor, leader_member_id, reason=reason.strip())
    await _claim_review_context(db, context)
    await db.commit()
    return revision


async def _review_audit(db, item, revision, fact, outcome, actor, member_id, reason=None):
    await audit.record_event(db, event_kind='revision_review', source='github_terminal_revision_service',
        occurred_at=datetime.utcnow(), actor=actor or audit.derive_actor(actor_kind='member', member_id=member_id),
        record_kind='action', action_outcome='applied', item_id=item.id, revision_id=revision.id,
        sanitized_reason=('Accepted' if fact.verdict == 'accepted' else 'Negative') + f' review {outcome}'
                         + (f': {reason}' if reason else ''),
        after_values={'review_id': fact.id, 'head_sha': fact.head_sha, 'verdict': fact.verdict,
                      'reviewer_member_id': fact.reviewer_member_id, 'outcome': outcome})


def _finalize_evidence(item, pull):
    """The merge evidence of a freshly read PR, or the plain reason it cannot be finalized."""
    from app.services.github_verification_service import github_verification_service as verification
    if verification._classify_pull(pull) != "merged" or pull.get("merged") is not True:
        raise ValueError("finalize_merged_not_merged")
    head = verification._head_sha(pull)
    if not isinstance(head, str) or not head or verification._pull_number(pull) != item.pr_number:
        raise ValueError("finalize_merged_context_changed")
    return {"pr_number": item.pr_number, "merged_head_sha": head, "merge_commit_sha": pull.get("merge_commit_sha"),
            "merged_at": pull.get("merged_at")}


async def _finalize_context(db, item, scope, pull):
    if item.dispatch_status in TERMINAL_ITEMS:
        raise ValueError("finalize_merged_item_terminal")
    if item.pr_number is None:
        raise ValueError("finalize_merged_pr_required")
    evidence = _finalize_evidence(item, pull)
    revision = await db.scalar(select(GithubAttemptScopeRevision).where(
        GithubAttemptScopeRevision.work_item_id == item.id,
        GithubAttemptScopeRevision.dispatch_nonce == item.dispatch_nonce,
        GithubAttemptScopeRevision.revision == item.active_scope_revision,
        GithubAttemptScopeRevision.status.not_in(TERMINAL_REVISIONS),
    ).execution_options(populate_existing=True))
    digest = _digest([_values(item), _values(revision) if revision is not None else None, _values(scope), evidence])
    return evidence, revision, digest


async def finalize_merged_preview(db, item, scope, read_pull):
    """Read-only: the fresh merge evidence and the digest an operator binds a finalize to. No lease or nonce."""
    evidence, revision, digest = await _finalize_context(db, item, scope, await read_pull())
    return {"work_item_id": item.id, "issue_number": item.issue_number, "dispatch_status": item.dispatch_status,
            "revision_status": revision.status if revision is not None else None, **evidence,
            "context_sha256": digest, "updated_at": format_utc_time(datetime.utcnow()),
            "limits": "Read-only evidence. A finalize records the merge and performs no merge, retry, lease or approval."}


async def finalize_merged_item(db, item, scope, read_pull, *, expected_context_sha256, operation_id, reason,
                               decided_by="an operator", actor=None, before_commit=None):
    """Record a merge that the poll cannot settle, from fresh merged-PR evidence and one operator decision.

    The PR is read again right before the write and must match the evidence the digest was bound to. It performs
    no merge, grants no authority and releases no workspace: the owner releases it normally afterwards.
    """
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("finalize_merged_reason_required")
    from app.models.database import GithubMaintenanceEvent
    from app.services.github_verification_service import github_verification_service as verification
    item_id = item.id
    operation = f"finalize_merged:{operation_id}"
    request_digest = _digest([item_id, expected_context_sha256, reason])
    old = await db.scalar(select(GithubMaintenanceEvent).where(GithubMaintenanceEvent.operation_id == operation))
    if old is not None:
        if old.work_item_id != item_id or old.request_sha256 != request_digest:
            raise ValueError("finalize_merged_replay_conflict")
        return {"status": "already_finalized", "work_item_id": item_id}
    _evidence, _revision, digest = await _finalize_context(db, item, scope, await read_pull())
    if digest != expected_context_sha256:
        raise ValueError("finalize_merged_context_changed")
    pull = await read_pull()  # fresh again, right before the write
    # The terminal writer next: it claims the loaded item, and nothing else can commit until this transaction ends.
    # Then the whole context the digest was bound to is read again under it. A refusal writes nothing.
    try:
        await lock_terminal_transition(db, item)
        await db.refresh(item)
        await db.refresh(scope)
        _evidence_now, _revision_now, digest_now = await _finalize_context(db, item, scope, pull)
        if digest_now != expected_context_sha256:  # the digest covers the item, revision, scope and merge evidence
            raise ValueError("finalize_merged_context_changed")
    except (TerminalRevisionContextChanged, ValueError) as exc:
        await db.rollback()
        raise ValueError(str(exc) if str(exc).startswith("finalize_merged_") else "finalize_merged_context_changed") from None
    db.add(GithubMaintenanceEvent(operation_id=operation, work_item_id=item_id,
                                  outcome="merged_item_finalized", request_sha256=request_digest))
    await verification._mark_merged_with_fact(db, item, pull, source="factory_maintenance.finalize_merged_item")
    item.status_note = f"Finalized as merged by {decided_by}: " + audit.sanitize_reason(reason)
    if actor is not None:
        # One distinct, idempotent action fact naming the authenticated caller; the merge outcome above is not repeated.
        await audit.record_event(db, event_kind="leader_recovery_finalize", source="github_terminal_revision_service.finalize_merged_item",
            occurred_at=datetime.utcnow(), actor=actor, scope_id=scope.id, item_id=item_id, action_outcome="applied",
            sanitized_reason="merged item finalized by the Leader", operation_id=operation,
            correlation_id=operation)
    if before_commit is not None:
        try:
            await before_commit()  # a delegated caller's authority fence, in this transaction, right before the commit
        except BaseException:
            await db.rollback()
            raise
    await db.commit()
    return {"status": "finalized", "work_item_id": item_id, **_evidence_now}
