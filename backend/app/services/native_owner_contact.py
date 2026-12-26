"""Fresh native work renews contact only for an unchanged, unexpired owner."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone

from sqlalchemy import exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.database import (
    AgentPaneBinding, AgentTeamPreset, AgentTeamSlot, GithubAttemptScopeRevision, GithubWorkItem,
    GithubWorkspace, MailAgentSession, MailPaneLifecycle, MailTeamMember, TeamGithubScope,
)
from app.services import agent_activity_service as activity
from app.services.factory_delivery_policy import effective_policy, owner_contact_windows
from app.services.github_approval_service import github_approval_service
from app.utils.json_columns import same_value

_NATIVE_RESPONSE_SECONDS = 2.0


def contact_context(item: GithubWorkItem, workspace: GithubWorkspace | None,
                     revision: GithubAttemptScopeRevision | None = None) -> tuple:
    return (
        item.dispatch_nonce, item.owner_slot_id, item.active_scope_revision, item.attempt_phase,
        item.dispatch_status, item.pr_number, item.ack_received_at,
        item.delivery_policy_revision, deepcopy(item.delivery_policy),
        (workspace.id, workspace.leased_item_id, workspace.lease_token, workspace.leased_at,
         workspace.path, workspace.leased_owner_pid, workspace.leased_owner_proc_start, workspace.enabled)
        if workspace is not None else None,
        (revision.id, revision.status, revision.dispatch_nonce, revision.revision, revision.phase,
         revision.owner_member_id, revision.owner_slot_id, revision.expected_workspace_id,
         revision.expected_lease_token_hash, revision.acknowledged_at) if revision is not None else None,
    )


async def refresh_contact_context(db: AsyncSession, item: GithubWorkItem,
                                  workspace: GithubWorkspace | None,
                                  revision: GithubAttemptScopeRevision | None,
                                  expected: tuple) -> bool:
    await db.refresh(item)
    if workspace is not None:
        await db.refresh(workspace)
    if revision is not None:
        await db.refresh(revision)
    return contact_context(item, workspace, revision) == expected


async def renew_native_owner_contact(db: AsyncSession, scope: TeamGithubScope,
                                     item: GithubWorkItem,
                                     workspace: GithubWorkspace | None,
                                     revision: GithubAttemptScopeRevision | None = None) -> bool:
    policy = effective_policy(item, scope)
    if (policy.owner_contact != "native" or item.dispatch_status != "dispatched"
            or not item.dispatch_nonce or workspace is None or not workspace.lease_token
            or workspace.leased_item_id != item.id or workspace.scope_id != scope.id
            or not workspace.enabled or not workspace.leased_owner_pid
            or not workspace.leased_owner_proc_start):
        return False
    if item.active_scope_revision:
        if (revision is None or revision.status != "active" or not revision.acknowledged_at
                or revision.work_item_id != item.id or revision.revision != item.active_scope_revision
                or revision.phase != item.attempt_phase
                or revision.dispatch_nonce != item.dispatch_nonce
                or revision.owner_slot_id != item.owner_slot_id
                or revision.expected_workspace_id != workspace.id
                or not github_approval_service.lease_token_matches(
                    workspace.lease_token, revision.expected_lease_token_hash)):
            return False
        activated = item.continuation_activated_at
        nudge = item.continuation_nudged_at
    else:
        if not item.ack_received_at:
            return False
        activated = item.dispatched_at
        nudge = item.last_nudge_at
    anchors = [value for value in (activated, workspace.lease_last_owner_contact_at) if value]
    if not anchors:
        return False
    anchor = max(anchors)
    preset = await db.get(AgentTeamPreset, scope.preset_id, populate_existing=True)
    if preset is None:
        return False
    idle, grace = owner_contact_windows(preset, policy)
    current_timers = exists(select(AgentTeamPreset.id).join(
        TeamGithubScope, TeamGithubScope.preset_id == AgentTeamPreset.id,
    ).where(
        TeamGithubScope.id == scope.id, AgentTeamPreset.id == preset.id,
        AgentTeamPreset.github_owner_idle_timeout_seconds == preset.github_owner_idle_timeout_seconds,
        AgentTeamPreset.github_nudge_grace_seconds == preset.github_nudge_grace_seconds,
    ))
    now = datetime.utcnow()
    # A new event cannot revive work that already passed its idle and grace limit.
    if now - anchor > timedelta(seconds=idle + grace) or (
        nudge is not None and nudge >= anchor and now - nudge > timedelta(seconds=grace)
    ):
        return False
    slot = await db.get(AgentTeamSlot, item.owner_slot_id)
    if slot is None or not slot.enabled or slot.preset_id != scope.preset_id:
        return False
    owner = (await db.execute(select(MailTeamMember).where(
        MailTeamMember.team_slot_id == slot.id, MailTeamMember.team_preset_id == scope.preset_id,
    ).order_by(MailTeamMember.updated_at.desc(), MailTeamMember.id.desc()).limit(1))).scalar_one_or_none()
    if owner is None or (revision is not None and revision.owner_member_id != owner.id):
        return False
    session = (await db.execute(select(MailAgentSession).where(
        MailAgentSession.member_id == owner.id,
        MailAgentSession.team_preset_id == scope.preset_id,
        MailAgentSession.team_slot_id == slot.id,
        MailAgentSession.provider == slot.provider,
        MailAgentSession.source == "mcp", MailAgentSession.closed_at.is_(None),
        MailAgentSession.mailbox_status == "connected",
        MailAgentSession.capability_token_hash.is_not(None),
    ).order_by(MailAgentSession.id.desc()).limit(1))).scalar_one_or_none()
    if (session is None or session.bound_pane_pid != workspace.leased_owner_pid
            or session.bound_pane_proc_start != workspace.leased_owner_proc_start
            or not session.cwd):
        return False
    if session.pid is None:
        return False
    try:
        auxiliary_state, auxiliary_start = activity._process(session.pid)
        registered = session.created_at.replace(tzinfo=timezone.utc) if session.created_at.tzinfo is None else session.created_at
        if (auxiliary_state in activity._STOPPED_STATES
                or activity._process_started_at(auxiliary_start) > registered
                or registered > datetime.now(timezone.utc) + timedelta(seconds=5)):
            return False
    except (OSError, ValueError):
        return False
    # Copy mutable ORM values before awaiting native observation.
    slot_options = dict(slot.launch_options or {})
    context = (item.dispatch_nonce, item.owner_slot_id, item.active_scope_revision,
               item.attempt_phase, item.delivery_policy_revision, item.delivery_policy)
    lease = (workspace.id, workspace.lease_token, workspace.leased_at,
             workspace.leased_owner_pid, workspace.leased_owner_proc_start,
             workspace.lease_last_owner_contact_at)
    workspace_path = workspace.path
    ack = revision.acknowledged_at if revision is not None else item.ack_received_at
    revision_hash = revision.expected_lease_token_hash if revision is not None else None
    member_id, session_id, provider, cwd = owner.id, session.id, slot.provider, session.cwd
    auxiliary_pid, registered_at = session.pid, session.created_at
    expected_binding = activity.private_binding_identity(
        provider, lease[3], lease[4], cwd,
        auxiliary_pid if provider == "pi-cli" else None,
        auxiliary_start if provider == "pi-cli" else None,
    )
    observations = await activity.observe_poll_team(
        db, scope.preset_id, timeout=_NATIVE_RESPONSE_SECONDS, source="owner_contact")
    if observations is None:
        return False
    try:
        observed = observations.get(slot.id)
        if (observed is None or observed.state != "working" or not observed.identity
                or observed.binding_identity != expected_binding
                or observed.observed_at is None):
            return False
        when = observed.observed_at
        if when.tzinfo is None:
            return False
        now = datetime.utcnow()
        age = datetime.now(timezone.utc) - when
        contact_at = when.astimezone(timezone.utc).replace(tzinfo=None)
        if not 0 <= age.total_seconds() <= 180 or contact_at <= max(anchors):
            return False
        process_state, process_start = activity._process(lease[3])
        if process_start != lease[4] or process_state in activity._STOPPED_STATES:
            return False
        if provider == "omp-cli":
            from app.services.omp_activity_service import bound_omp_process
            member = bound_omp_process(lease[3], lease[4], slot.id, slot_options.get("session_id"), cwd)
            if member is None or (member.pid, member.start) != (auxiliary_pid, auxiliary_start):
                return False
        auxiliary_state, current_auxiliary_start = activity._process(auxiliary_pid)
        if auxiliary_state in activity._STOPPED_STATES or current_auxiliary_start != auxiliary_start:
            return False
    except (OSError, ValueError):
        return False
    if now - anchor > timedelta(seconds=idle + grace) or (
        nudge is not None and nudge >= anchor and now - nudge > timedelta(seconds=grace)
    ):
        return False
    newer_member = aliased(MailTeamMember)
    newer_session = aliased(MailAgentSession)
    owner_current = exists(select(MailTeamMember.id).where(
        MailTeamMember.id == member_id, MailTeamMember.team_slot_id == slot.id,
        MailTeamMember.team_preset_id == scope.preset_id,
        ~exists(select(newer_member.id).where(
            newer_member.team_slot_id == slot.id,
            newer_member.team_preset_id == scope.preset_id,
            or_(newer_member.updated_at > MailTeamMember.updated_at,
                (newer_member.updated_at == MailTeamMember.updated_at) & (newer_member.id > member_id)),
        )),
    ))
    session_current = exists(select(MailAgentSession.id).where(
        MailAgentSession.id == session_id, MailAgentSession.member_id == member_id,
        MailAgentSession.team_preset_id == scope.preset_id, MailAgentSession.team_slot_id == slot.id,
        MailAgentSession.provider == provider, MailAgentSession.source == "mcp",
        MailAgentSession.pid == auxiliary_pid, MailAgentSession.created_at == registered_at,
        MailAgentSession.bound_pane_pid == lease[3], MailAgentSession.bound_pane_proc_start == lease[4],
        MailAgentSession.cwd == cwd, MailAgentSession.closed_at.is_(None),
        MailAgentSession.mailbox_status == "connected", MailAgentSession.capability_token_hash.is_not(None),
        ~exists(select(newer_session.id).where(
            newer_session.member_id == member_id, newer_session.team_slot_id == slot.id,
            newer_session.team_preset_id == scope.preset_id, newer_session.source == "mcp",
            newer_session.closed_at.is_(None), newer_session.mailbox_status == "connected",
            newer_session.id > session_id,
        )),
    ))
    current_item = exists(select(GithubWorkItem.id).where(
        GithubWorkItem.id == item.id, GithubWorkItem.scope_id == scope.id,
        GithubWorkItem.dispatch_status == "dispatched", GithubWorkItem.dispatch_nonce == context[0],
        GithubWorkItem.owner_slot_id == context[1], GithubWorkItem.active_scope_revision == context[2],
        GithubWorkItem.attempt_phase == context[3], GithubWorkItem.delivery_policy_revision == context[4],
        same_value(GithubWorkItem.delivery_policy, context[5]),
        GithubWorkItem.continuation_activated_at == activated if revision is not None else GithubWorkItem.dispatched_at == activated,
        GithubWorkItem.ack_received_at == ack if revision is None else True,
        GithubWorkItem.continuation_nudged_at == nudge if revision is not None else GithubWorkItem.last_nudge_at == nudge,
    ))
    conditions = [
        GithubWorkspace.id == lease[0], GithubWorkspace.leased_item_id == item.id,
        GithubWorkspace.scope_id == scope.id, GithubWorkspace.enabled.is_(True),
        GithubWorkspace.path == workspace_path, GithubWorkspace.lease_token == lease[1],
        GithubWorkspace.leased_at == lease[2], GithubWorkspace.leased_owner_pid == lease[3],
        GithubWorkspace.leased_owner_proc_start == lease[4], GithubWorkspace.lease_last_owner_contact_at == lease[5],
        current_item, owner_current, session_current, current_timers,
        exists(select(AgentTeamSlot.id).where(
            AgentTeamSlot.id == slot.id, AgentTeamSlot.preset_id == scope.preset_id,
            AgentTeamSlot.enabled.is_(True), AgentTeamSlot.provider == provider,
            same_value(AgentTeamSlot.launch_options, slot_options),
        )),
        exists(select(AgentPaneBinding.id).where(
            AgentPaneBinding.preset_id == scope.preset_id, AgentPaneBinding.slot_id == slot.id,
            AgentPaneBinding.pane_pid == lease[3], AgentPaneBinding.pane_proc_start == lease[4],
        )),
        ~exists(select(MailPaneLifecycle.pane_pid).where(
            MailPaneLifecycle.pane_pid == lease[3], MailPaneLifecycle.pane_proc_start == lease[4],
            MailPaneLifecycle.retired_at.is_not(None),
        )),
    ]
    if revision is not None:
        conditions.append(exists(select(GithubAttemptScopeRevision.id).where(
            GithubAttemptScopeRevision.id == revision.id, GithubAttemptScopeRevision.status == "active",
            GithubAttemptScopeRevision.work_item_id == item.id, GithubAttemptScopeRevision.revision == context[2],
            GithubAttemptScopeRevision.dispatch_nonce == context[0], GithubAttemptScopeRevision.owner_slot_id == context[1],
            GithubAttemptScopeRevision.phase == context[3],
            GithubAttemptScopeRevision.owner_member_id == member_id,
            GithubAttemptScopeRevision.expected_workspace_id == lease[0],
            GithubAttemptScopeRevision.expected_lease_token_hash == revision_hash,
            GithubAttemptScopeRevision.acknowledged_at == ack,
        )))
    result = await db.execute(update(GithubWorkspace).where(*conditions).values(
        lease_last_owner_contact_at=contact_at,
    ).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        return False
    from app.services.owner_observation_pause import end_waiting_after_contact

    await end_waiting_after_contact(db, item.id, contact_at)
    await db.commit()
    await db.refresh(workspace)
    await db.refresh(item)
    return True
