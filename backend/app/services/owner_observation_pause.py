"""Preserve approved work during a bounded observation gap. Never infer progress."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path

from sqlalchemy import and_, exists, or_, select, update

from app.models.database import (
    AgentPaneBinding, AgentTeamSlot, GithubApprovalRequest, GithubAttemptScopeRevision,
    GithubOwnerObservationPause, GithubWorkItem, GithubWorkspace, MailAgentSession,
    MailPaneLifecycle, MailTeamMember, TeamGithubScope,
)
from app.services import agent_activity_service as activity
from app.services import decision_wait_service as decision_waits
from app.services import factory_audit_service as audit
from app.services.factory_delivery_policy import effective_policy
from app.services.github_approval_service import github_approval_service
from app.services.session_recovery import recover_session
from app.services.agent_mail_service import MCP_HEARTBEAT_TTL_SECONDS
from app.utils.peer_process import process_is_confirmed_dead

REASON = "owner_observation_unavailable"
_GAPS = {"observation_unavailable", "observation_incomplete", "native_log_unavailable",
         "native_log_unreadable",
         "no_native_event", "history_window_exceeded"}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def observation_wait_key(item):
    nudge = item.continuation_nudged_at if item.active_scope_revision else item.last_nudge_at
    return _digest([item.id, item.dispatch_nonce, item.active_scope_revision, nudge]) if nudge else None


def blocking_observation_wait(item, now):
    record = GithubOwnerObservationPause
    return exists(select(record.id).where(
        record.work_item_id == item.id,
        or_(record.status == "paused", and_(record.status == "waiting",
            record.wait_key == observation_wait_key(item), record.deadline > now)),
    ))


async def _end_waiting(db, *conditions, now, outcome):
    record = GithubOwnerObservationPause
    ended = (await db.execute(update(record).where(
        record.status == "waiting", *conditions,
    ).values(status="ended").returning(record.id, record.work_item_id))).all()
    for pause_id, item_id in ended:
        await audit.record_event(
            db, event_kind="observation_wait_ended", source="owner_observation_pause._end_waiting",
            occurred_at=now, actor=audit.derive_actor(actor_kind="system"), item_id=item_id,
            operation_id=f"observation_wait_ended:{pause_id}", action_outcome=outcome,
            before_values={"status": "waiting"}, after_values={"status": "ended", "wait_pause_id": pause_id},
        )


async def end_waiting_after_contact(db, item_id, now):
    """Use only after a fenced owner-contact update in the same transaction."""
    await _end_waiting(db, GithubOwnerObservationPause.work_item_id == item_id,
                       now=now, outcome="contact_renewed")


async def expire_waiting_observations(db, scope_id, *item_filters, now):
    """Retire superseded waits while the current wait can still become an operator pause."""
    record = GithubOwnerObservationPause
    work = GithubWorkItem
    expired = and_(record.status == "waiting", record.deadline <= now)
    items = (await db.execute(select(
        work.id, work.dispatch_status, work.dispatch_nonce, work.active_scope_revision,
        work.last_nudge_at, work.continuation_nudged_at,
    ).where(work.scope_id == scope_id, *item_filters, exists(select(record.id).where(
        record.work_item_id == work.id, expired,
    ))))).all()
    for item in items:
        key = observation_wait_key(item) if item.dispatch_status == "dispatched" else None
        same_context = exists(select(work.id).where(
            work.id == item.id, work.scope_id == scope_id, *item_filters,
            work.dispatch_status == item.dispatch_status, work.dispatch_nonce == item.dispatch_nonce,
            work.active_scope_revision == item.active_scope_revision, work.last_nudge_at == item.last_nudge_at,
            work.continuation_nudged_at == item.continuation_nudged_at,
        ))
        await _end_waiting(db, record.work_item_id == item.id, record.deadline <= now,
                           record.wait_key != key, same_context, now=datetime.utcnow(), outcome="expired")


def _values(row, omitted=()):
    return {column.name: getattr(row, column.name) for column in row.__table__.columns
            if column.name not in omitted}


def _process_identity(slot, session, workspace):
    """Check actual process lifetime and executable. Read no native transcript."""
    pid, start = workspace.leased_owner_pid, workspace.leased_owner_proc_start
    state, actual = activity._process(pid)
    if actual != start or state in activity._STOPPED_STATES or not session.pid:
        raise ValueError("owner_identity_unavailable")
    auxiliary_state, auxiliary_start = activity._process(session.pid)
    born = activity._process_started_at(auxiliary_start)
    registered = session.created_at.replace(tzinfo=timezone.utc)
    if (auxiliary_state in activity._STOPPED_STATES or born > registered
            or registered > datetime.now(timezone.utc) + timedelta(seconds=5)):
        raise ValueError("owner_generation_unavailable")
    options = slot.launch_options or {}
    if (slot.provider in {"claude-code", "codex-cli", "muse-cli", "antigravity-cli"}
            and not activity._canonical_session_id(options.get("session_id"))):
        raise ValueError("owner_native_identity_changed")
    if slot.provider == "claude-code":
        from app.services.claude_activity_service import _identity
        if not _identity(pid, options.get("session_id")):
            raise ValueError("owner_native_identity_changed")
    elif slot.provider == "codex-cli":
        from app.services.codex_process_identity import explicit_resume
        native_id = activity._canonical_session_id(options.get("session_id"))
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        if not native_id or not explicit_resume(argv, native_id):
            raise ValueError("owner_native_identity_changed")
    elif slot.provider == "muse-cli":
        from app.services.providers.muse_cli import is_muse_command
        native_id = activity._canonical_session_id(options.get("session_id"))
        argv = [os.fsdecode(part) for part in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0") if part]
        resumed = "resume" in argv and argv.index("resume") + 1 < len(argv) and argv[argv.index("resume") + 1] == native_id
        if not native_id or not argv or not is_muse_command(argv[0]) or not resumed:
            raise ValueError("owner_native_identity_changed")
    elif slot.provider == "antigravity-cli":
        from app.services.providers.antigravity_cli import exact_resumed_conversation
        # Only this provider's exact resume command for the saved conversation. A first plain launch is
        # identified by the activity observer from the process's presence lock (#737).
        native_id = activity._canonical_session_id(options.get("session_id"))
        # Keep every argument position; only the final NUL terminator is removed, so an
        # empty argument reaches the exact parser and is refused.
        fields = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        if fields and fields[-1] == b"":
            fields.pop()
        argv = [os.fsdecode(field) for field in fields]
        if not native_id or activity._canonical_session_id(exact_resumed_conversation(argv)) != native_id:
            raise ValueError("owner_native_identity_changed")
    elif slot.provider == "pi-cli":
        from app.services.pi_activity_service import _native_process
        state, _uid = _native_process(session.pid, auxiliary_start, pid, start, session.cwd)
        if state in activity._STOPPED_STATES:
            raise ValueError("owner_native_identity_changed")
    elif slot.provider == "omp-cli":
        from app.services.omp_activity_service import bound_omp_process
        member = bound_omp_process(pid, start, slot.id, options.get("session_id"), session.cwd)
        if member is None or (member.pid, member.start) != (session.pid, auxiliary_start):
            raise ValueError("owner_native_identity_changed")
    elif slot.provider == "opencode-cli":
        from app.services.opencode_process_identity import is_current_member
        # The exact `opencode <dir> --standalone --session <saved id>` member on OpenCode 2,
        # registered from the pane or its own private server (#731).
        if not is_current_member(pid, start, options.get("session_id"), session.pid):
            raise ValueError("owner_native_identity_changed")
    else:
        raise ValueError("owner_provider_unsupported")
    # A process can exit or be replaced during argv inspection.
    final_state, final_start = activity._process(pid)
    auxiliary_state, final_auxiliary_start = activity._process(session.pid)
    if (final_start != start or final_state in activity._STOPPED_STATES
            or final_auxiliary_start != auxiliary_start or auxiliary_state in activity._STOPPED_STATES):
        raise ValueError("owner_identity_changed")
    return auxiliary_start


async def bound_authority(db, scope, item):
    """Capture private authority. Call under the item write lock before mutation."""
    await db.refresh(item)
    await db.refresh(scope)
    if (item.dispatch_status not in {"dispatched", "escalated"} or not item.dispatch_nonce
            or item.handoff_state == "pending" or not scope.enabled):
        raise ValueError("observation_pause_context_changed")
    slot = await db.get(AgentTeamSlot, item.owner_slot_id, populate_existing=True)
    if slot is None or not slot.enabled or slot.preset_id != scope.preset_id:
        raise ValueError("owner_slot_unavailable")
    member = (await db.scalars(select(MailTeamMember).where(
        MailTeamMember.team_preset_id == scope.preset_id, MailTeamMember.team_slot_id == slot.id,
    ).order_by(MailTeamMember.updated_at.desc(), MailTeamMember.id.desc()).limit(1)
      .execution_options(populate_existing=True))).one_or_none()
    if member is None or member.participant_kind != "team_slot":
        raise ValueError("owner_member_unavailable")
    workspace = (await db.scalars(select(GithubWorkspace).where(
        GithubWorkspace.leased_item_id == item.id).limit(2)
        .execution_options(populate_existing=True))).one_or_none()
    if (workspace is None or workspace.scope_id != scope.id or not workspace.enabled
            or not workspace.lease_token or not workspace.leased_owner_pid
            or not workspace.leased_owner_proc_start):
        raise ValueError("owner_workspace_changed")
    sessions = list((await db.scalars(select(MailAgentSession).where(
        MailAgentSession.member_id == member.id, MailAgentSession.team_preset_id == scope.preset_id,
        MailAgentSession.team_slot_id == slot.id, MailAgentSession.source == "mcp",
        MailAgentSession.closed_at.is_(None), MailAgentSession.mailbox_status == "connected",
        MailAgentSession.capability_token_hash.is_not(None),
    ).order_by(MailAgentSession.id.desc()).limit(257)
      .execution_options(populate_existing=True))).all())
    if not sessions or len(sessions) > 256:
        raise ValueError("owner_generation_unavailable")
    live=[]
    for candidate in sessions:
        if not candidate.last_seen_at:
            raise ValueError("owner_generation_unavailable")
        if not 0 <= (datetime.utcnow()-candidate.last_seen_at).total_seconds() <= MCP_HEARTBEAT_TTL_SECONDS:
            continue
        try:
            state,_start=activity._process(candidate.pid)
        except (OSError,ValueError,TypeError,IndexError):
            if not process_is_confirmed_dead(candidate.pid):
                live.append(candidate)
            continue
        # T/t is a live stopped process. Unknown records remain competitors.
        # Known zombie/exit states cannot continue to act.
        if state not in {"Z","X","x"}:
            live.append(candidate)
    if len(live)!=1 or live[0].id!=sessions[0].id:
        raise ValueError("owner_generation_ambiguous")
    session = sessions[0]
    if (session.provider != slot.provider or session.bound_pane_pid != workspace.leased_owner_pid
            or session.bound_pane_proc_start != workspace.leased_owner_proc_start or not session.cwd
            or not session.last_seen_at or not 0 <= (datetime.utcnow() - session.last_seen_at).total_seconds() <= MCP_HEARTBEAT_TTL_SECONDS):
        raise ValueError("owner_generation_unavailable")
    bindings = list((await db.scalars(select(AgentPaneBinding).where(
        AgentPaneBinding.preset_id == scope.preset_id, AgentPaneBinding.slot_id == slot.id,
    ).execution_options(populate_existing=True))).all())
    if (len(bindings) != 1 or bindings[0].pane_pid != workspace.leased_owner_pid
            or bindings[0].pane_proc_start != workspace.leased_owner_proc_start):
        raise ValueError("owner_binding_changed")
    retired = await db.scalar(select(MailPaneLifecycle.pane_pid).where(
        MailPaneLifecycle.pane_pid == workspace.leased_owner_pid,
        MailPaneLifecycle.pane_proc_start == workspace.leased_owner_proc_start,
        MailPaneLifecycle.retired_at.is_not(None)))
    if retired:
        raise ValueError("owner_binding_retired")
    inputs = await activity._team_inputs(db, scope.preset_id, 256)
    current = [entry for entry in inputs if entry[0] == slot.id]
    if len(current) != 1 or current[0][4] or len(current[0][3]) != 1:
        raise ValueError("owner_binding_ambiguous")
    auxiliary_start = _process_identity(slot, session, workspace)
    revisions = list((await db.scalars(select(GithubAttemptScopeRevision).where(
        GithubAttemptScopeRevision.work_item_id == item.id).order_by(GithubAttemptScopeRevision.id)
        .execution_options(populate_existing=True))).all())
    approvals = list((await db.scalars(select(GithubApprovalRequest).where(
        GithubApprovalRequest.work_item_id == item.id).order_by(GithubApprovalRequest.id)
        .execution_options(populate_existing=True))).all())
    if any(row.status == "pending" for row in approvals):
        raise ValueError("owner_approval_changed")
    if item.active_scope_revision:
        selected = [row for row in revisions if row.dispatch_nonce == item.dispatch_nonce
                    and row.revision == item.active_scope_revision]
        if len(selected) != 1:
            raise ValueError("owner_revision_changed")
        revision = selected[0]
        actual = [row for row in approvals if row.id == revision.approval_request_id]
        if (revision.status != "active" or not revision.approved_at or not revision.delivered_at
                or not revision.acknowledged_at or revision.recovery_checkpoint_stage not in (None, "ack_open")
                or revision.owner_member_id != member.id or revision.owner_slot_id != slot.id
                or revision.phase != item.attempt_phase or revision.expected_workspace_id != workspace.id
                or not github_approval_service.lease_token_matches(workspace.lease_token, revision.expected_lease_token_hash)
                or len(actual) != 1 or actual[0].status != "approved"
                or actual[0].dispatch_nonce != item.dispatch_nonce
                or actual[0].scope_revision_id != revision.id):
            raise ValueError("owner_approval_changed")
    else:
        # Use the dispatch service's canonical initial ACK predicate.
        from app.services.github_dispatch_service import github_dispatch_service
        if not item.ack_received_at or not github_dispatch_service._ack_satisfied(item):
            raise ValueError("owner_ack_missing")
        actual = [row for row in approvals if row.request_kind == "initial_plan"
                  and row.dispatch_nonce == item.dispatch_nonce and row.status == "approved"
                  and row.owner_member_id == member.id]
        if len(actual) != 1:
            raise ValueError("owner_approval_changed")
    data = {"item": _values(item, ("updated_at", "github_updated_at", "issue_title", "issue_url",
                                "dispatch_status", "escalation_reason", "status_note")),
            "scope": _values(scope, ("updated_at", "last_polled_at", "last_poll_error", "auth_state")),
            "slot": _values(slot, ("updated_at",)), "member": _values(member, ("updated_at", "last_seen_at", "last_inbox_checked_at")),
            "session": _values(session, ("last_seen_at", "updated_at")), "workspace": _values(workspace, ("updated_at",)),
            "bindings": [_values(row) for row in bindings], "auxiliary_start": auxiliary_start,
            "revisions": [_values(row) for row in revisions], "approvals": [_values(row) for row in approvals]}
    return _digest(data), workspace, session


async def _lock_item(db, item):
    result = await db.execute(update(GithubWorkItem).where(
        GithubWorkItem.id == item.id, GithubWorkItem.dispatch_nonce == item.dispatch_nonce,
        GithubWorkItem.active_scope_revision == item.active_scope_revision,
        GithubWorkItem.dispatch_status == item.dispatch_status,
    ).values(updated_at=GithubWorkItem.updated_at).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        raise ValueError("observation_pause_context_changed")


async def handle_observation_gap(db, scope, item):
    """Called after the existing nudge grace. Return True only for a recorded wait/pause."""
    policy = effective_policy(item, scope)
    if policy.owner_observation_wait_seconds is None or policy.owner_contact != "native":
        return False
    inspected = False
    try:
        expected, _workspace, _session = await bound_authority(db, scope, item)
        inspected = True
        values = await activity.observe_poll_team(db, scope.preset_id, timeout=2, source="owner_observation_gap")
        observed = values.get(item.owner_slot_id) if values is not None else None
        # An unavailable read still needs the independent bound checks below.
        gap = values is None or (observed is not None and observed.state == "unknown" and observed.reason in _GAPS)
        # Native observation can stage its own records. Keep them outside the
        # pause transaction, whose fence and writes belong to this item.
        await db.commit()
        async with db.begin():
            await _lock_item(db, item)
            current, _workspace, session = await bound_authority(db, scope, item)
            if current != expected or item.dispatch_status != "dispatched":
                raise ValueError("observation_pause_context_changed")
            if not gap:
                return False
            key = observation_wait_key(item)
            if key is None:
                raise ValueError("observation_pause_nudge_missing")
            record = await db.scalar(select(GithubOwnerObservationPause).where(GithubOwnerObservationPause.wait_key == key))
            now = datetime.utcnow()
            if record is None:
                record = GithubOwnerObservationPause(work_item_id=item.id, wait_key=key, authority_sha256=current,
                    deadline=now + timedelta(seconds=policy.owner_observation_wait_seconds))
                db.add(record)
            elif record.status != "waiting" or record.authority_sha256 != current:
                return False
            elif now >= record.deadline:
                record.status = "paused"
                record.paused_at = now
                record.resume_deadline = now + timedelta(seconds=policy.owner_observation_resume_seconds)
                item.dispatch_status = "escalated"
                item.escalation_reason = REASON
                item.status_note = "Native observation is unavailable. The approved owner is preserved. Inspect the recorded observation pause before resuming."
                item.updated_at = now
                # #1338: the owner now waits for the operator to resume this pause.
                await decision_waits.record_pause_wait_started(
                    db, record, item_id=item.id, owner_member_id=session.member_id,
                    source="owner_observation_pause.handle_observation_gap")
        if record.status == "paused" and record.notice_status == "pending":
            from app.services.github_dispatch_service import github_dispatch_service
            # Persist first. A failed external notice must not roll back the pause.
            try:
                await github_dispatch_service.notify_team(db, item=item,
                    subject=f"Observation pause: issue #{item.issue_number}",
                    body_markdown=(f"Observation pause {record.id} preserves the approved owner and finite budgets. "
                        "The operator must inspect this recorded pause. Use the observation-pause API for current details. "
                        "Do not restart, retry or propose new authority. Publish the operator action in the main issue."),
                    payload={"kind": "github_owner_observation_pause", "work_item_id": item.id, "pause_id": record.id})
                record.notice_status = "sent"
            except Exception as error:
                await recover_session(db, error, discard=True)
                record.notice_status = "uncertain"
            await db.commit()
        return True
    except (OSError, ValueError) as error:
        if inspected:
            # Release any observation or notice writes and restore the monitor's loaded rows.
            await recover_session(db, error, discard=True)
        # The monitor must not escalate a context changed during its await.
        return inspected
    except BaseException:
        if inspected:
            await db.rollback()
        raise


async def resume_observation_pause(db, item, scope, pause_id, reason, actor=None):
    """An operator resumes only the unchanged recorded pause. No new approval is created.

    #1338: ``actor`` is the authenticated caller's, recorded on the wait's end; none stays unknown.
    """
    record = await db.get(GithubOwnerObservationPause, pause_id, populate_existing=True)
    if record is None or record.work_item_id != item.id:
        raise ValueError("observation_pause_not_found")
    if record.status == "resumed":
        if record.operator_reason != reason:
            raise ValueError("observation_resume_replay_conflict")
        return {"pause_id": record.id, "status": "already_resumed"}
    if (record.status != "paused" or record.resume_deadline is None
            or datetime.utcnow() >= record.resume_deadline
            or item.dispatch_status != "escalated" or item.escalation_reason != REASON):
        raise ValueError("observation_pause_not_resumable")
    await _lock_item(db, item)
    await db.refresh(record)
    current, _workspace, _session = await bound_authority(db, scope, item)
    if (record.status != "paused" or current != record.authority_sha256
            or item.dispatch_status != "escalated" or item.escalation_reason != REASON
            or record.resume_deadline is None or datetime.utcnow() >= record.resume_deadline):
        raise ValueError("observation_pause_context_changed")
    now = datetime.utcnow()
    record.status = "resumed"
    record.resumed_at = now
    record.operator_reason = reason
    item.dispatch_status = "dispatched"
    item.escalation_reason = None
    item.status_note = "The operator resumed the unchanged observation pause. Approved scope and budgets remain."
    # A bounded new nudge grace is an operator recovery interval, not agent progress.
    if item.active_scope_revision:
        item.continuation_nudged_at = now
    else:
        item.last_nudge_at = now
    item.updated_at = now
    record.resume_context_key = _digest([item.id, item.dispatch_nonce, item.owner_slot_id,
                                        item.active_scope_revision, item.last_nudge_at])
    await decision_waits.record_pause_wait_ended(
        db, pause_id=record.id, item_id=item.id, outcome="resumed", ended_at=now, actor=actor,
        source="owner_observation_pause.resume_observation_pause")
    await db.commit()
    return {"pause_id": record.id, "status": "resumed", "resumed_at": now.isoformat()}


async def initial_recovery_grace(db, item, idle_anchor):
    """An unchanged operator resume gives one grace, never a full idle interval."""
    key = _digest([item.id, item.dispatch_nonce, item.owner_slot_id,
                   item.active_scope_revision, item.last_nudge_at])
    record = await db.scalar(select(GithubOwnerObservationPause).where(
        GithubOwnerObservationPause.work_item_id == item.id,
        GithubOwnerObservationPause.status == "resumed",
        GithubOwnerObservationPause.resume_context_key == key,
    ))
    return bool(record and record.resumed_at and idle_anchor <= record.resumed_at)
