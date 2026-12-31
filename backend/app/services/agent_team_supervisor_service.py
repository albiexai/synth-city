"""Observe optional supervision. A promise grants no execution authority."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Literal

from sqlalchemy import JSON, exists, insert, literal, select, update

from app.models.api_model import utc_datetime
from app.models.database import (AgentTeamPreset, AgentTeamSlot, FactoryContextKey, MailAgentSession, MailExternalActor,
                                 MailMessage, MailReceipt, MailTeamMember)
from app.services import access_revocation, factory_audit_service as audit
from app.services.factory_audit_service import sanitize_text

MINIMUM_GRACE_SECONDS = 30 * 60
MAX_PROMISE_SECONDS = 24 * 60 * 60
MAX_NOTE_LENGTH = 200


def clean_note(note: str | None) -> str | None:
    """Remove control characters and redact credential-shaped text."""
    if note is None:
        return None
    printable = "".join(character if character.isprintable() else " " for character in note)
    return sanitize_text(" ".join(printable.split()), limit=MAX_NOTE_LENGTH) or None


def validate_promise(next_check_at: datetime, *, now: datetime) -> datetime:
    """Accept a future promise of at most 24 hours."""
    promise, current = utc_datetime(next_check_at), utc_datetime(now)
    if not current < promise <= current + timedelta(seconds=MAX_PROMISE_SECONDS):
        raise ValueError("supervisor_next_check_invalid")
    return promise


def supervisor_address(actor) -> dict | None:
    """Return a public Mail address without actor credentials."""
    if actor is None:
        return None
    return {"actor_id": actor.id, "address": f"external_actor:{actor.id}",
            "display_name": clean_note(actor.display_name)}


def supervisor_observation(team, *, now: datetime | None = None, actor=None, quiet: bool = False,
                           team_context_key: str | None = None) -> dict:
    """Derive health from the controller clock and the stored promise.

    ``quiet``: the team is paused with no remaining work (#1132), so a late or absent check-in raises no attention.
    The status itself stays truthful.
    """
    current = utc_datetime(now or datetime.now(timezone.utc))
    actor_id = team.supervisor_actor_id
    if actor is not None and actor.id != actor_id:
        actor = None
    checked = team.supervisor_checked_at if actor_id is not None else None
    promised = team.supervisor_next_check_at if actor_id is not None else None
    checked = utc_datetime(checked) if checked is not None else None
    promised = utc_datetime(promised) if promised is not None else None
    interval = max(0, (promised - checked).total_seconds()) if checked and promised else 0
    override = team.supervisor_grace_seconds
    grace = override if override is not None else max(MINIMUM_GRACE_SECONDS, int(2 * interval))
    if actor_id is None:
        status = "none"
    elif checked is None or promised is None:
        status = "absent"
    elif current < promised:
        status = "healthy"
    elif current < promised + timedelta(seconds=grace):
        status = "late"
    else:
        status = "absent"
    return {"status": status, "actor_id": actor_id,
            "address": supervisor_address(actor), "checked_at": checked, "next_check_at": promised,
            "grace_seconds": grace, "binding_version": int(getattr(team, "supervisor_binding_version", 0) or 0),
            "team_context_key": team_context_key,
            "note": clean_note(team.supervisor_note) if actor_id is not None else None,
            "attention": "Supervisor check-in overdue" if status in {"late", "absent"} and not quiet else None}


def _report_observation(team, **options) -> dict:
    observation = supervisor_observation(team, **options)
    if observation["actor_id"] is not None and team.supervisor_last_run_id is not None:
        observation["run_id"] = team.supervisor_last_run_id
    return observation


async def team_needs_no_supervision(db, team) -> bool:
    """A paused team with no unfinished work item in any of its scopes, whatever filter a reader applies (#1132)."""
    if team.autonomy_enabled:
        return False
    from app.models.database import GithubWorkItem, TeamGithubScope
    from app.services.work_item_states import FINISHED_STATUSES
    unfinished = await db.scalar(select(GithubWorkItem.id).join(
        TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id).where(
        TeamGithubScope.preset_id == team.id, GithubWorkItem.dispatch_status.not_in(FINISHED_STATUSES)).limit(1))
    return unfinished is None


def _current_binding(team):
    """Protect observations and promises against a concurrent binding change."""
    return (AgentTeamPreset.id == team.id,
            AgentTeamPreset.supervisor_actor_id == team.supervisor_actor_id,
            AgentTeamPreset.supervisor_checked_at == team.supervisor_checked_at,
            AgentTeamPreset.supervisor_next_check_at == team.supervisor_next_check_at,
            AgentTeamPreset.supervisor_grace_seconds == team.supervisor_grace_seconds,
            AgentTeamPreset.supervisor_binding_version == team.supervisor_binding_version,
            AgentTeamPreset.supervisor_observed_status == team.supervisor_observed_status)


async def _team(db, preset_id):
    return await db.scalar(select(AgentTeamPreset).where(AgentTeamPreset.id == preset_id)
                           .execution_options(populate_existing=True))


def active_team_key_subquery():
    """The active context key of the team row of the enclosing statement. It is a column of that statement, so the team and
    its key always come from the same snapshot (#1298): a team that is replaced between two reads cannot pair its old
    binding with the key of the replacement."""
    return (select(FactoryContextKey.context_key).where(
        FactoryContextKey.key_kind == "team", FactoryContextKey.numeric_id == AgentTeamPreset.id,
        FactoryContextKey.retired_at.is_(None)).limit(1).scalar_subquery())


async def _team_and_key(db, preset_id):
    row = (await db.execute(select(AgentTeamPreset, active_team_key_subquery().label("team_context_key"))
                            .where(AgentTeamPreset.id == preset_id).execution_options(populate_existing=True))).first()
    return (None, None) if row is None else (row[0], row[1])


async def _commit_event(db, **event):
    """Keep the supervisor mutation and its audit event in one transaction."""
    try:
        await audit.record_event(db, **event)
        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def observe_supervisor(db, preset_id: int, *, now: datetime | None = None) -> dict | None:
    """Record each observed clock transition once. Do not wake or run an agent."""
    current = utc_datetime(now or datetime.now(timezone.utc))
    team, team_key = await _team_and_key(db, preset_id)
    if team is None:
        return None
    actor = await db.get(MailExternalActor, team.supervisor_actor_id) if team.supervisor_actor_id else None
    observation = _report_observation(team, now=current, actor=actor, quiet=await team_needs_no_supervision(db, team),
                                         team_context_key=team_key)
    old_status, new_status = team.supervisor_observed_status, observation["status"]
    if old_status == new_status or (old_status is None and new_status == "none"):
        return observation
    result = await db.execute(update(AgentTeamPreset).where(*_current_binding(team))
        .values(supervisor_observed_status=new_status).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        await db.rollback()
        raise ValueError("supervisor_binding_changed")
    await _commit_event(db, event_kind="policy_change", source="agent_team_supervisor.clock",
        occurred_at=current, actor=audit.derive_actor(actor_kind="system"), team_preset_id=preset_id,
        before_values={"supervisor_status": old_status}, after_values={"supervisor_status": new_status},
        sanitized_reason="supervisor_status_changed")
    return observation


async def apply_binding(db, preset_id: int, *, actor_id: int | None, grace_seconds: int | None,
                        set_grace: bool, recording_actor: dict | None, expected_binding_version: int | None = None,
                        expected_team_context_key: str | None = None, now: datetime | None = None,
                        reason: str | None = None, source: Literal["team", "factory"] = "team") -> dict:
    """Apply a binding and its audit event in the caller’s transaction.

    ``expected_binding_version`` and ``expected_team_context_key``: when given (they come together), the write applies only to
    the binding that the caller reviewed, in the team lifetime (the active context key) that the caller reviewed. The key is
    also checked inside the UPDATE, so a delete that commits first makes the update match no row.
    The check and the write are one atomic update (``_current_binding`` holds the version), so a removal and a
    rebinding of the same actor cannot be mistaken for the reviewed binding. Omitted: the write is not checked.
    """
    from app.services.conversation.authority import cancel_for

    current = utc_datetime(now or datetime.now(timezone.utc))
    team = await _team(db, preset_id)
    if team is None:
        raise ValueError("supervisor_team_missing")
    protected = expected_binding_version is not None
    if protected and (expected_binding_version != team.supervisor_binding_version
            or expected_team_context_key != await audit.current_context_key(db, "team", preset_id)):
        raise ValueError("supervisor_binding_changed")
    actor = await db.get(MailExternalActor, actor_id) if actor_id is not None else None
    if actor_id is not None and actor is None:
        raise ValueError("supervisor_actor_missing")
    old_actor, old_grace = team.supervisor_actor_id, team.supervisor_grace_seconds
    new_source = source if actor_id is not None else None
    expected_binding = _current_binding(team)
    # Mail sends lock the actor before reading its bound teams. Keep that lock order here.
    actor_ids = {bound_id for bound_id in (old_actor, actor_id) if bound_id is not None}
    if actor_ids:
        await db.execute(select(MailExternalActor.id).where(MailExternalActor.id.in_(actor_ids))
                         .order_by(MailExternalActor.id).with_for_update())
    values = {"supervisor_actor_id": actor_id, "updated_at": current.replace(tzinfo=None),
              "supervisor_binding_source": new_source,
              "supervisor_last_run_id": None,
              "supervisor_binding_version": AgentTeamPreset.supervisor_binding_version + 1}
    if actor_id != old_actor:
        values.update(supervisor_checked_at=None, supervisor_next_check_at=None, supervisor_note=None,
                      supervisor_observed_status="absent" if actor_id is not None else "none")
    if set_grace or actor_id is None:
        values["supervisor_grace_seconds"] = grace_seconds if actor_id is not None else None
    key_still_active = (exists().where(FactoryContextKey.key_kind == "team", FactoryContextKey.numeric_id == preset_id,
                                       FactoryContextKey.context_key == expected_team_context_key,
                                       FactoryContextKey.retired_at.is_(None)),) if protected else ()
    result = await db.execute(update(AgentTeamPreset).where(*expected_binding, *key_still_active)
        .values(**values).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        raise ValueError("supervisor_binding_changed")
    if actor_ids:
        await db.execute(update(MailExternalActor).where(MailExternalActor.id.in_(actor_ids))
                         .values(was_bound_as_supervisor=True))
    new_grace = values.get("supervisor_grace_seconds", old_grace)
    await audit.record_event(db, event_kind="policy_change", source="agent_team_supervisor.registration",
        occurred_at=current, actor=recording_actor or audit.derive_actor(actor_kind="operator"), team_preset_id=preset_id,
        before_values={"supervisor_actor_id": old_actor, "supervisor_grace_seconds": old_grace},
        after_values={"supervisor_actor_id": actor_id, "supervisor_grace_seconds": new_grace},
        sanitized_reason=reason if reason is not None else (
            "supervisor_registered" if actor_id is not None else "supervisor_removed"
        ))
    if actor_id != old_actor:
        access_revocation.recheck_after_commit(db)
        # A failed launch only takes back the binding that it made a moment ago.
        if old_actor is not None and reason != "supervisor_session_launch_failed":
            await cancel_for(db, actor_id=old_actor, reason="team_lost", now=current.replace(tzinfo=None))
    return {"actor_id": actor_id, "grace_seconds": new_grace,
            "binding_version": team.supervisor_binding_version + 1}


async def bind_supervisor(db, preset_id: int, *, actor_id: int | None,
                          grace_seconds: int | None, set_grace: bool, now: datetime | None = None,
                          expected_binding_version: int | None = None,
                          expected_team_context_key: str | None = None,
                          recording_actor: dict | None = None) -> dict:
    """Commit an operator-selected binding, then observe its current status."""
    from app.services.factory_supervisor import lock_registered_actor, sync_factory_supervisor
    from app.services.team_directors_service import serialize_policy_write

    current = utc_datetime(now or datetime.now(timezone.utc))
    try:
        # Manual bindings and factory sync share this lock.
        await serialize_policy_write(db)
        if actor_id is None:
            await lock_registered_actor(db)
        await apply_binding(db, preset_id, actor_id=actor_id, grace_seconds=grace_seconds,
            set_grace=set_grace, recording_actor=recording_actor, expected_binding_version=expected_binding_version,
            expected_team_context_key=expected_team_context_key, now=current)
        if actor_id is None:
            await sync_factory_supervisor(db, recording_actor=recording_actor or audit.derive_actor(actor_kind="operator"))
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return await observe_supervisor(db, preset_id, now=current)


async def supervisor_checkin(db, actor, preset_id: int, next_check_at: datetime,
                             note: str | None = None, *, now: datetime | None = None,
                             managed: tuple[str, str] | None = None,
                             via: str = "token") -> dict:
    """Accept a promise only from the currently bound external actor."""
    from app.services.operations_health_service import operations_health_service, resolve_uncovered_notices
    from app.services.agent_mail_service import ActorCredential, agent_mail_service
    from app.services.supervisor_ownership import lock_owned_actor, owned_actor_allows_team

    current = utc_datetime(now or datetime.now(timezone.utc))
    promise = validate_promise(next_check_at, now=current)
    team = await _team(db, preset_id)
    if (team is None or team.supervisor_actor_id != actor.id
            or not await owned_actor_allows_team(db, actor.id, preset_id)):
        raise PermissionError("supervisor_actor_not_bound")
    credential = ActorCredential.of(actor)
    await observe_supervisor(db, preset_id, now=current)
    if managed is None:
        await agent_mail_service.lock_actor_credential(db, actor.id, credential)
    else:  # The run's report token let this request in, and the update below checks it.
        await lock_owned_actor(db, actor.id)
    team = await _team(db, preset_id)
    if (team is None or team.supervisor_actor_id != actor.id
            or not await owned_actor_allows_team(db, actor.id, preset_id)):
        raise PermissionError("supervisor_actor_not_bound")
    previous_status = team.supervisor_observed_status
    guards = list(_current_binding(team))
    if managed is not None:
        from app.services.supervisor_runner.store import report_authority
        guards.append(report_authority(*managed, preset_id).scalar_subquery() == actor.id)
    result = await db.execute(update(AgentTeamPreset).where(*guards)
        .values(supervisor_checked_at=current.replace(tzinfo=None),
                supervisor_last_run_id=managed[0] if managed else None, supervisor_checkin_via=via,
                supervisor_next_check_at=promise.replace(tzinfo=None), supervisor_note=clean_note(note),
                supervisor_observed_status="healthy").execution_options(synchronize_session=False))
    if result.rowcount != 1:
        await db.rollback()
        raise PermissionError("supervisor_actor_not_bound")
    await resolve_uncovered_notices(db, preset_id, now=current.replace(tzinfo=None))
    if via == "token":
        await operations_health_service.stage_supervisor_overlap(db, actor_id=actor.id, now=current.replace(tzinfo=None))
    if managed is None:  # The session can expire while the writes above wait for a lock.
        await db.flush()
        await agent_mail_service.require_live_session(db, credential)
    else:
        from app.models.database import SupervisorRunEvent
        db.add(SupervisorRunEvent(run_id=managed[0], event="report_authorized"))
    if previous_status != "healthy":
        await _commit_event(db, event_kind="policy_change", source="agent_team_supervisor.clock",
            occurred_at=current, actor=audit.derive_actor(actor_kind="system"), team_preset_id=preset_id,
            before_values={"supervisor_status": previous_status}, after_values={"supervisor_status": "healthy"},
            sanitized_reason="supervisor_status_changed")
    else:
        await db.commit()
    team, team_key = await _team_and_key(db, preset_id)
    if team is None:
        # The check-in is committed, and the team was deleted before the response. The caller refreshes (HTTP 409).
        raise ValueError("supervisor_binding_changed")
    result = _report_observation(team, now=current, actor=actor, quiet=await team_needs_no_supervision(db, team),
                                    team_context_key=team_key)
    from app.services.github_team_idle_service import github_team_idle_service
    from sqlalchemy.ext.asyncio import async_sessionmaker
    # The check-in is already committed. Isolate observation rollback/expiry from
    # the authenticated caller; do not re-observe or advance the Supervisor clock.
    from app.services.maintainer_messages import unread_count
    async with async_sessionmaker(db.bind, expire_on_commit=False)() as observation_db:
        result["maintainer_unread_count"] = await unread_count(observation_db, preset_id, actor.id)
        result["team_idle"] = await github_team_idle_service.projection(observation_db, preset_id, now=current)
        # Unanswered explicit requests (#752), in the same isolated session. A failure of this read
        # becomes an incomplete view; it never undoes the promise committed above.
        from app.services.mail_request_stall_service import mail_request_stall_service
        result["unanswered_requests"] = await mail_request_stall_service.projection(
            observation_db, preset_id, now=current)
    return result


async def send_supervisor_message(db, session, request):
    """Store a direct actor message only for a currently bound team member."""
    member = await db.get(MailTeamMember, session.member_id)
    slot = await db.get(AgentTeamSlot, session.team_slot_id) if session.team_slot_id else None
    if (member is None or slot is None or member.team_slot_id != slot.id
            or session.team_preset_id != slot.preset_id or member.team_preset_id != slot.preset_id):
        raise PermissionError("supervisor_address_not_bound")
    current = datetime.now(timezone.utc).replace(tzinfo=None)
    payload = {"supervisor_actor_id": request.actor_id}
    statement = insert(MailMessage).from_select(
        ["kind", "sender_member_id", "audience_type", "audience_id", "subject",
         "body_markdown", "payload", "created_at"],
        select(literal("message"), literal(member.id), literal("team_preset"), literal(str(slot.preset_id)),
               literal(request.subject), literal(request.body_markdown), literal(payload, type_=JSON),
               literal(current)).select_from(AgentTeamPreset).where(
                   AgentTeamPreset.id == slot.preset_id,
                   AgentTeamPreset.supervisor_actor_id == request.actor_id,
                   select(MailTeamMember.id).where(MailTeamMember.id == member.id,
                       MailTeamMember.team_preset_id == slot.preset_id,
                       MailTeamMember.team_slot_id == slot.id).exists(),
                   select(AgentTeamSlot.id).where(AgentTeamSlot.id == slot.id,
                       AgentTeamSlot.preset_id == slot.preset_id).exists(),
                   select(MailAgentSession.id).where(MailAgentSession.id == session.id,
                       MailAgentSession.member_id == member.id, MailAgentSession.team_slot_id == slot.id,
                       MailAgentSession.team_preset_id == slot.preset_id, MailAgentSession.closed_at.is_(None),
                       MailAgentSession.capability_token_hash == session.capability_token_hash).exists()
               )).returning(MailMessage.id)
    message_id = (await db.execute(statement)).scalar_one_or_none()
    if message_id is None:
        await db.rollback()
        raise PermissionError("supervisor_address_not_bound")
    db.add(MailReceipt(message_id=message_id, member_id=member.id, read_at=current))
    await db.commit()
    from app.services.agent_mail_service import agent_mail_service
    message = await db.get(MailMessage, message_id)
    return await agent_mail_service._message_response(db, message, member.id)


def _is_native_wait_notice(root) -> bool:
    payload = root.payload
    return (root.sender_member_id is None and root.sender_actor_id is None
        and root.recipient_member_id is None and root.subject == "Waiting for input"
        and isinstance(payload, dict) and set(payload) == {"notice", "slot_id", "reason", "supervisor_actor_id"}
        and payload["notice"] == "native_input_wait" and type(payload["slot_id"]) is int and payload["slot_id"] > 0
        and payload["reason"] in {"question", "trust", "sign_in"})


def _is_leader_ack_wait_notice(root) -> bool:
    payload = root.payload
    return (getattr(root, "sender_type", None) == "system"
        and root.sender_member_id is None and root.sender_actor_id is None
        and root.recipient_member_id is None and root.subject == "Leader approval waiting"
        and isinstance(payload, dict) and set(payload) == {
            "notice", "work_item_id", "approval_request_id", "leader_slot_id", "supervisor_actor_id"}
        and payload["notice"] == "leader_ack_wait"
        and all(type(payload[key]) is int and payload[key] > 0 for key in (
            "work_item_id", "approval_request_id", "leader_slot_id", "supervisor_actor_id")))


def _is_auto_merge_not_fired_notice(root) -> bool:
    payload = root.payload
    return (getattr(root, "sender_type", None) == "system"
        and root.sender_member_id is None and root.sender_actor_id is None
        and root.recipient_member_id is None and root.subject == "Auto-merge did not fire"
        and isinstance(payload, dict) and set(payload) == {
            "notice", "work_item_id", "pr_number", "reason", "detail", "head_sha", "supervisor_actor_id"}
        and payload["notice"] == "auto_merge_not_fired"
        and all(type(payload[key]) is int and payload[key] > 0 for key in (
            "work_item_id", "pr_number", "supervisor_actor_id"))
        and payload["reason"] in {"auto_merge_cap_reached", "item_not_eligible"}
        and isinstance(payload["detail"], str) and bool(payload["detail"])
        and (payload["head_sha"] is None or isinstance(payload["head_sha"], str)))


def _is_effort_ceiling_notice(root) -> bool:
    payload = root.payload
    return (getattr(root, "sender_type", None) == "system"
        and root.sender_member_id is None and root.sender_actor_id is None
        and root.recipient_member_id is None and root.subject == "Effort ceiling reached"
        and isinstance(payload, dict) and set(payload) == {
            "notice", "work_item_id", "issue_number", "limit_minutes", "extension_minutes", "ceiling_minutes",
            "requested_minutes", "supervisor_actor_id"}
        and payload["notice"] == "effort_ceiling_reached"
        and all(type(payload[key]) is int and payload[key] > 0 for key in (
            "work_item_id", "issue_number", "limit_minutes", "ceiling_minutes", "requested_minutes",
            "supervisor_actor_id"))
        and type(payload["extension_minutes"]) is int and payload["extension_minutes"] >= 0)


def _is_operations_finding_notice(root) -> bool:
    payload = root.payload
    return (getattr(root, "sender_type", None) == "system"
        and root.sender_member_id is None and root.sender_actor_id is None
        and root.recipient_member_id is None and root.subject == "Operations finding"
        and isinstance(payload, dict) and set(payload) == {
            "notice", "finding_id", "kind", "subject", "detail", "supervisor_actor_id"}
        and payload["notice"] == "operations_finding"
        and all(type(payload[key]) is int and payload[key] > 0 for key in ("finding_id", "supervisor_actor_id"))
        and payload["kind"] in {
            "verifying_after_merge", "item_skipped", "admission_missing", "poll_rolled_back",
            "workspace_provision_failed", "dependency_links_unreadable", "dependency_base_mismatch",
            "ready_list_unreadable", "repository_renamed", "dispatch_round_overdue",
            "plan_unacknowledged", "host_warning", "host_critical"}
        and all(isinstance(payload[key], str) and bool(payload[key]) for key in ("subject", "detail")))


def _is_time_away_notice(root) -> bool:
    payload = root.payload
    return (getattr(root, "sender_type", None) == "system"
        and root.sender_member_id is None and root.sender_actor_id is None
        and root.recipient_member_id is None and root.subject == "Time away"
        and isinstance(payload, dict) and set(payload) == {
            "notice", "gap_id", "reason", "started_at", "ended_at", "supervisor_actor_id"}
        and payload["notice"] in {"host_time_away", "host_team_not_started"}
        and payload["reason"] in {"computer", "sleep", "controller"}
        and all(type(payload[key]) is int and payload[key] > 0 for key in ("gap_id", "supervisor_actor_id"))
        and all(isinstance(payload[key], str) and bool(payload[key]) for key in ("started_at", "ended_at")))


def _is_wake_followup_notice(root) -> bool:
    payload = root.payload
    optional_positive = lambda value: value is None or (type(value) is int and value > 0)
    return (getattr(root, "sender_type", None) == "system"
        and root.sender_member_id is None and root.sender_actor_id is None
        and root.recipient_member_id is None and root.subject == "Re-wake without activity"
        and isinstance(payload, dict) and set(payload) == {
            "notice", "member_id", "slot_id", "attempt_id", "issue_number", "supervisor_actor_id"}
        and payload["notice"] == "wake_followup_silent"
        and all(type(payload[key]) is int and payload[key] > 0 for key in (
            "member_id", "attempt_id", "supervisor_actor_id"))
        and optional_positive(payload["slot_id"]) and optional_positive(payload["issue_number"]))


def _is_provider_refusal_notice(root) -> bool:
    payload = root.payload
    optional_positive = lambda value: value is None or (type(value) is int and value > 0)
    return (getattr(root, "sender_type", None) == "system"
        and root.sender_member_id is None and root.sender_actor_id is None
        and root.recipient_member_id is None and root.subject == "Provider refusal"
        and isinstance(payload, dict) and set(payload) == {
            "notice", "member_id", "slot_id", "work_item_id", "issue_number", "supervisor_actor_id"}
        and payload["notice"] == "provider_refusal"
        and all(type(payload[key]) is int and payload[key] > 0 for key in (
            "member_id", "slot_id", "supervisor_actor_id"))
        and optional_positive(payload["work_item_id"]) and optional_positive(payload["issue_number"]))


def _is_issue_milestone_notice(root) -> bool:
    payload = root.payload
    return (root.sender_type == "system" and root.sender_member_id is None and root.sender_actor_id is None
            and root.recipient_member_id is None and root.subject == "Issue milestone changed"
            and isinstance(payload, dict) and set(payload) == {"notice", "supervisor_actor_id"}
            and payload["notice"] == "issue_milestone_changed"
            and type(payload["supervisor_actor_id"]) is int and payload["supervisor_actor_id"] > 0)


CAMPAIGN_ASK_NOTICE_KEYS = frozenset({
    "kind", "campaign_id", "snapshot_version_id", "snapshot_version", "calculation_version", "role", "agent_key",
    "request_token", "supervisor_actor_id"})


def _is_campaign_ask(root) -> bool:
    """#1260: the Director's ask of the Supervisor about a campaign; the reply is a message in its thread.
    ``root`` can be a stored message or its response, so the check reads only fields that both have."""
    payload = root.payload
    return (root.sender_type == "system" and root.sender_member_id is None and root.sender_actor_id is None
            and root.recipient_member_id is None and isinstance(payload, dict)
            and set(payload) == CAMPAIGN_ASK_NOTICE_KEYS and payload["kind"] == "campaign_ask"
            and payload["role"] == "supervisor" and type(payload["supervisor_actor_id"]) is int
            and payload["supervisor_actor_id"] > 0)


def is_supervisor_message(root) -> bool:
    if (root.audience_type != "team_preset" or root.thread_root_id is not None
            or not isinstance(root.payload, dict) or "supervisor_actor_id" not in root.payload):
        return False
    if root.kind == "context_request":
        payload = root.payload
        is_pace_request = (root.sender_type == "system" and root.sender_member_id is None and root.sender_actor_id is None
                           and root.recipient_member_id is None
                           and set(payload) == {"kind", "campaign_id", "snapshot_version_id", "snapshot_version",
                                                "supervisor_actor_id"}
                           and payload["kind"] == "campaign_pace_summary"
                           and all(type(payload[key]) is int and payload[key] > 0 for key in payload if key != "kind"))
        return _is_campaign_ask(root) or is_pace_request
    return (root.kind == "message"
            and (root.sender_member_id is not None or _is_native_wait_notice(root)
                 or _is_leader_ack_wait_notice(root) or _is_auto_merge_not_fired_notice(root)
                 or _is_effort_ceiling_notice(root) or _is_operations_finding_notice(root) or _is_wake_followup_notice(root)
                 or _is_time_away_notice(root)
                 or _is_provider_refusal_notice(root) or _is_issue_milestone_notice(root) or _is_campaign_ask(root)))


async def require_supervisor_thread(db, actor, root) -> None:
    """A direct supervisor thread belongs only to its current bound actor."""
    from app.services.supervisor_ownership import owned_actor_allows_team

    if not is_supervisor_message(root):
        raise PermissionError("supervisor_actor_not_bound")
    team = await db.scalar(select(AgentTeamPreset.id).where(
        AgentTeamPreset.id == root.audience_id, AgentTeamPreset.supervisor_actor_id == actor.id))
    if (team is None or root.payload.get("supervisor_actor_id") != actor.id
            or not await owned_actor_allows_team(db, actor.id, team)):
        raise PermissionError("supervisor_actor_not_bound")


async def supervisor_inbox(db, actor, *, limit: int = 50):
    """Return bounded direct messages for teams the actor currently supervises."""
    from app.services.supervisor_ownership import teams_acting

    teams = await teams_acting(db, actor.id)
    if teams is None:
        teams = set(await db.scalars(select(AgentTeamPreset.id).where(AgentTeamPreset.supervisor_actor_id == actor.id)))
    if not teams:
        raise PermissionError("supervisor_actor_not_bound")
    roots = (await db.scalars(select(MailMessage).where(
        MailMessage.thread_root_id.is_(None), MailMessage.kind.in_(("message", "context_request")),
        MailMessage.audience_type == "team_preset",
        MailMessage.audience_id.in_([str(team_id) for team_id in teams]),
        MailMessage.payload["supervisor_actor_id"].as_integer() == actor.id)
        .order_by(MailMessage.id.desc()).limit(max(1, min(100, limit))))).all()
    from app.services.agent_mail_service import agent_mail_service
    return [await agent_mail_service._message_response(db, root, None) for root in roots if is_supervisor_message(root)]
