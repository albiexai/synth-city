"""Reserve and launch a managed Supervisor on its own tmux server."""

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from typing import Any, Literal, Protocol
from uuid import uuid4

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import AgentTeamPreset, AgentTeamSlot, MailExternalActor, SupervisorSession, TeamDirector, TeamGithubScope
from app.services import agent_team_supervisor_service as binding
from app.services import factory_audit_service as audit
from app.services.agent_bridge import spawn
from app.services.agent_config_client import prepare_workspace_trust_via_helper, uses_agent_config
from app.services.external_agent_mail_service import external_agent_mail_service
from app.services.factory_supervisor import sync_factory_supervisor
from app.services.github_workspace_service import GithubWorkspaceError, github_workspace_service
from app.services.principal import Principal
from app.services.providers.base import SpawnCommandOptions
from app.services.supervisor_ownership import is_active_team_director
from app.services.team_directors_service import serialize_policy_write
from app.services.user_sessions import signin_enabled
from app.utils.peer_process import read_proc_stat

from .store import active_for_actor
from .tmux import SUPERVISOR_SESSION_PREFIX


class SupervisorLaunch(BaseModel):
    preset_id: int = Field(gt=0, le=2**31 - 1, strict=True)
    scope_id: int = Field(gt=0, le=2**31 - 1, strict=True)
    provider: Literal["claude-code", "codex-cli"]
    model: str | None = Field(default=None, min_length=1, max_length=200)
    effort: str | None = Field(default=None, min_length=1, max_length=40)
    confirm_external_stopped: bool = False


class SupervisorSessionError(ValueError):
    def __init__(self, code: str, status: int = 409):
        super().__init__(code)
        self.code = code
        self.status = status


class Spawner(Protocol):
    def spawn_session(self, provider_id: str, options: SpawnCommandOptions, **kwargs: Any) -> dict: ...
    def kill_session(self, session_name: str, *, supervisor: bool) -> dict: ...


def require_signin() -> None:
    if not signin_enabled():
        raise SupervisorSessionError("supervisor_sessions_require_signin")


def require_user(principal: Principal | None) -> Principal:
    if not isinstance(principal, Principal) or principal.credential != "session":
        raise SupervisorSessionError("signin_required", 403)
    return principal


async def _owned_actor(db: AsyncSession, user_id: int, preset_id: int) -> MailExternalActor:
    actor = await db.scalar(
        select(MailExternalActor)
        .join(AgentTeamPreset, AgentTeamPreset.supervisor_actor_id == MailExternalActor.id)
        .join(TeamDirector, TeamDirector.preset_id == AgentTeamPreset.id)
        .where(
            TeamDirector.user_id == user_id,
            MailExternalActor.owner_user_id == user_id,
            MailExternalActor.revoked_at.is_(None),
            MailExternalActor.browser_user_id.is_(None),
            MailExternalActor.browser_admission.is_(None),
        )
        .order_by((AgentTeamPreset.id == preset_id).desc(), AgentTeamPreset.id)
        .limit(1)
    )
    if actor is None:
        return await external_agent_mail_service.stage_owned_actor(db, owner_user_id=user_id)
    return actor


async def _authorized_scope(db: AsyncSession, principal: Principal, request: SupervisorLaunch) -> TeamGithubScope:
    if not await is_active_team_director(db, request.preset_id, principal.user_id):
        raise SupervisorSessionError("not_team_director", 403)
    scope = await db.get(TeamGithubScope, request.scope_id, populate_existing=True)
    if scope is None or scope.preset_id != request.preset_id:
        raise SupervisorSessionError("supervisor_scope_mismatch")
    return scope


async def _reserve(
    db: AsyncSession, principal: Principal, request: SupervisorLaunch, recording_actor: dict,
) -> tuple[SupervisorSession, TeamGithubScope, str, int | None]:
    await serialize_policy_write(db)
    scope = await _authorized_scope(db, principal, request)
    team = await db.get(AgentTeamPreset, request.preset_id, populate_existing=True)
    actor = await _owned_actor(db, principal.user_id, request.preset_id)
    if team.supervisor_binding_source == "team" and team.supervisor_actor_id != actor.id:
        raise SupervisorSessionError("team_has_other_supervisor")
    if (team.supervisor_actor_id == actor.id and team.supervisor_checkin_via == "token"
            and team.supervisor_checked_at is not None and not request.confirm_external_stopped):
        checked_at = binding.utc_datetime(team.supervisor_checked_at)
        grace = binding.supervisor_observation(team)["grace_seconds"]
        if checked_at + timedelta(seconds=grace) > datetime.now(timezone.utc):
            raise SupervisorSessionError("external_supervisor_recent")
    if await active_for_actor(db, actor.id) is not None:
        raise SupervisorSessionError("supervisor_session_active")

    record = SupervisorSession(
        actor_id=actor.id, owner_user_id=principal.user_id, preset_id=request.preset_id,
        scope_id=request.scope_id, provider=request.provider, model=request.model, effort=request.effort,
    )
    db.add(record)
    try:
        await db.flush()
    except IntegrityError as exc:
        reason = str(exc.orig)
        if "uix_supervisor_session_active_actor" in reason or "UNIQUE constraint failed: supervisor_sessions.actor_id" in reason:
            raise SupervisorSessionError("supervisor_session_active") from None
        raise
    record.tmux_session = f"{SUPERVISOR_SESSION_PREFIX}{actor.id}-{record.id}"
    if request.provider == "claude-code":
        record.harness_session_id = str(uuid4())
    binding_version = None
    if team.supervisor_actor_id != actor.id or team.supervisor_binding_source != "team":
        applied = await binding.apply_binding(
            db, request.preset_id, actor_id=actor.id, grace_seconds=None, set_grace=False,
            recording_actor=recording_actor, reason="supervisor_session_launch",
        )
        binding_version = applied["binding_version"]
    await db.commit()
    return record, scope, actor.display_name, binding_version


def _scope_identity(scope: TeamGithubScope) -> tuple[str, str, str, str]:
    return scope.repo_path, scope.repo_owner, scope.repo_name, scope.base_ref


async def _recheck_launch_context(
    db: AsyncSession, principal: Principal, request: SupervisorLaunch,
    actor_id: int, scope_identity: tuple[str, str, str, str],
) -> None:
    try:
        current_scope = await _authorized_scope(db, principal, request)
    except SupervisorSessionError as exc:
        raise SupervisorSessionError("supervisor_launch_context_changed") from exc
    team = await db.get(AgentTeamPreset, request.preset_id, populate_existing=True)
    actor = await db.get(MailExternalActor, actor_id, populate_existing=True)
    if (_scope_identity(current_scope) != scope_identity
            or team is None or team.supervisor_actor_id != actor_id
            or actor is None or actor.owner_user_id != principal.user_id or actor.revoked_at is not None):
        raise SupervisorSessionError("supervisor_launch_context_changed")


async def _launch_options(db: AsyncSession, record: SupervisorSession, directory: str) -> SpawnCommandOptions:
    configured = await db.scalar(
        select(AgentTeamSlot.launch_options)
        .where(AgentTeamSlot.preset_id == record.preset_id, AgentTeamSlot.provider == record.provider,
               AgentTeamSlot.enabled.is_(True))
        .order_by(AgentTeamSlot.id)
        .limit(1)
    ) or {}
    return SpawnCommandOptions(
        directory=directory, session_id=record.harness_session_id,
        model=record.model or configured.get("model"),
        reasoning_effort=record.effort or configured.get("reasoning_effort"),
        platform=configured.get("platform") or "anthropic",
        aws_region=configured.get("aws_region"),
        aws_profile=configured.get("aws_profile"),
        bedrock_model=configured.get("bedrock_model") if not record.model and not configured.get("model") else None,
    )


def _identity(result: dict) -> tuple[str, int, str, str]:
    pane = result.get("pane_id")
    pid = result.get("pane_pid")
    if not isinstance(pane, str) or re.fullmatch(r"%[0-9]+", pane) is None or type(pid) is not int or pid < 1:
        raise SupervisorSessionError("supervisor_identity_unproven")
    stat = read_proc_stat(pid)
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if stat is None or not stat[1].isdigit() or not boot:
        raise SupervisorSessionError("supervisor_identity_unproven")
    return pane, pid, stat[1], boot


async def _audit_launch(db: AsyncSession, record: SupervisorSession, actor: dict, outcome: str) -> None:
    await audit.record_event(
        db, event_kind="supervisor_session.launch", source="supervisor_sessions",
        occurred_at=datetime.now(timezone.utc), actor=actor, team_preset_id=record.preset_id,
        scope_id=record.scope_id, action_outcome=outcome, sanitized_reason=record.end_reason,
        after_values={"supervisor_actor_id": record.actor_id, "provider": record.provider,
                      "slot_model": record.model, "supervisor_status": record.state},
    )


async def _record_failure(
    db: AsyncSession, session_id: int, version: int | None, actor: dict, code: str, *, definite: bool,
) -> None:
    await db.rollback()
    await serialize_policy_write(db)
    record = await db.get(SupervisorSession, session_id, populate_existing=True)
    record.end_reason = code
    if definite:
        record.state = "failed"
        record.ended_at = datetime.now(timezone.utc).replace(tzinfo=None)
        if version is not None:
            team = await db.get(AgentTeamPreset, record.preset_id, populate_existing=True)
            if (team is not None and team.supervisor_actor_id == record.actor_id
                    and team.supervisor_binding_source == "team" and team.supervisor_binding_version == version):
                await binding.apply_binding(
                    db, record.preset_id, actor_id=None, grace_seconds=None, set_grace=False,
                    recording_actor=actor, reason="supervisor_session_launch_failed",
                )
                await sync_factory_supervisor(db, recording_actor=actor)
    await _audit_launch(db, record, actor, "failed")
    await db.commit()


async def _cleanup_spawn(spawner: Spawner, name: str) -> bool:
    try:
        removed = await asyncio.to_thread(spawner.kill_session, name, supervisor=True)
        return removed.get("killed") is True
    except Exception:
        return False


async def launch(
    db: AsyncSession, principal: Principal, request: SupervisorLaunch, *, spawner: Spawner = spawn,
) -> SupervisorSession:
    require_signin()
    require_user(principal)
    actor = audit.derive_actor(actor_kind="operator")
    try:
        record, scope, display_name, version = await _reserve(db, principal, request, actor)
    except Exception:
        await db.rollback()
        raise

    session_id, name = record.id, record.tmux_session
    spawned = None
    try:
        scope_identity = _scope_identity(scope)
        checkout = await github_workspace_service.prepare_supervisor_checkout(
            scope, record.actor_id, actor_display_name=display_name,
        )
        trust_prepared = None
        if uses_agent_config(record.provider):
            trust_prepared = await asyncio.to_thread(
                prepare_workspace_trust_via_helper, record.provider, str(checkout),
            )
        # Recheck the launch authority after checkout and trust setup.
        await serialize_policy_write(db)
        await _recheck_launch_context(db, principal, request, record.actor_id, scope_identity)
        options = await _launch_options(db, record, str(checkout))
        spawned = await asyncio.to_thread(
            spawner.spawn_session, record.provider, options, session_name=name, supervisor=True,
            extra_env={"SYNTH_CITY_SUPERVISOR_SESSION_ID": str(session_id)},
            workspace_trust_prepared=trust_prepared,
        )
        if spawned.get("session_name") != name:
            raise SupervisorSessionError("supervisor_identity_unproven")
        record.pane_id, record.pane_pid, record.pane_proc_start, record.boot_id = _identity(spawned)
        record.checkout_path = str(checkout)
        record.model = options.model or options.bedrock_model
        record.effort = options.reasoning_effort
        record.state = "running"
        record.started_at = record.verified_at = datetime.now(timezone.utc).replace(tzinfo=None)
        await _audit_launch(db, record, actor, "succeeded")
        await db.commit()
        return record
    except Exception as exc:
        if spawned is not None:
            definite = spawned.get("session_name") == name and await _cleanup_spawn(spawner, name)
        else:
            definite = not (isinstance(exc, spawn.SpawnSessionError) and exc.outcome_uncertain)
        code = "supervisor_launch_failed"
        if isinstance(exc, SupervisorSessionError):
            code = exc.code
        elif isinstance(exc, GithubWorkspaceError):
            code = exc.block_code
        if not definite:
            code = "supervisor_launch_unconfirmed"
        await _record_failure(db, session_id, version, actor, code, definite=definite)
        if isinstance(exc, SupervisorSessionError) and definite:
            raise
        raise SupervisorSessionError(code) from None
