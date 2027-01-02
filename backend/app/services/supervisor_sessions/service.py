"""Reserve and launch a managed Supervisor on its own tmux server."""

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import json
import re
import shlex
import subprocess
import sys
from typing import Any, Literal, Protocol, TYPE_CHECKING, get_args
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from app import database
from app.config import listed_permission_modes, settings
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, FactoryUser, MailExternalActor, SupervisorSession, TeamDirector, TeamGithubScope,
    UserSession,
)
from app.services import access_revocation
from app.services.agent_mail_install_service import (
    MCP_SERVER_NAME, claude_launch_config, codex_mail_launch, ensure_supervisor_mail, shim_path,
)
from app.services import agent_team_supervisor_service as binding
from app.services import factory_audit_service as audit
from app.services.agent_bridge import spawn
from app.services.agent_config_client import (
    AgentConfigBusy, AgentConfigError, prepare_workspace_trust_via_helper, uses_agent_config,
)
from app.services.external_agent_mail_service import external_agent_mail_service
from app.services.factory_supervisor import sync_factory_supervisor
from app.services.github_dispatch_service import github_dispatch_service
from app.services.github_workspace_service import GithubWorkspaceError, github_workspace_service
from app.services.principal import Principal
from app.services.providers.base import SpawnCommandOptions, UnattendedLaunch
from app.services.providers.launch_contract import PROVIDER_REASONING_EFFORTS
from app.services.providers.platform_env import build_platform_env
from app.services.supervisor_ownership import is_active_admin, is_active_team_director
from app.services.supervisor_sessions import writer
from app.services.team_directors_service import serialize_policy_write
from app.services.user_sessions import SESSION_END_COLUMNS, session_has_ended
from app.utils.path_utils import resolve_scope_user
from app.utils.peer_process import read_proc_stat

from .charter import CHAT_REVISION, charter
from .private_folders import claude_project_folder
from .store import ENDED_WITHOUT_STOP, active_for_actor, ended_without_stop
from .tmux import PaneProbe, SUPERVISOR_SESSION_PREFIX, supervisor_tmux_command, supervisor_tmux_problem

if TYPE_CHECKING:
    from app.services.factory_setup.supervisor import SetupExpectation

logger = logging.getLogger(__name__)
_PENDING_REMOVALS = "supervisor_sessions.pending_removals"
_removal_tasks: set[asyncio.Task[None]] = set()
# Codes a launch failure may log. Any other code attribute could carry text from outside, so it is never logged.
_LOGGABLE_CODES = frozenset({
    "agent_config_busy", "agent_config_refused", "supervisor_checkout_failed", "supervisor_checkout_mismatch",
})

PermissionMode = Literal["unattended", "ask", "full_access"]
OLD_SESSION_MODE: PermissionMode = "ask"  # a session from before v4.7 has no recorded mode
_UNKNOWN_CHOICE = "unknown"
# The factory's API in a Supervisor's own terminal. The charter names it, and the unattended mode allows only this form.
SUPERVISOR_API_COMMAND = f"{sys.executable} {Path(shim_path()).with_name('supervisor_api.py')}"
# All that Claude Code may use in the unattended mode; it refuses the rest without a question. This is not a sandbox:
# an allowed git or gh command can start other programs. Add a rule only for a step that failed in a live trial.
CLAUDE_UNATTENDED_TOOLS = (
    f"mcp__{MCP_SERVER_NAME}",
    "Read", "Glob", "Grep", "Edit(./**)", "Write(./**)",
    "Bash(git status *)", "Bash(git diff *)", "Bash(git log *)", "Bash(git show *)", "Bash(git fetch *)",
    "Bash(git switch *)", "Bash(git add *)", "Bash(git commit *)", "Bash(git push *)", "Bash(git tag *)",
    "Bash(gh issue *)", "Bash(gh pr *)", "Bash(gh run *)", "Bash(gh release *)",
    f"Bash({SUPERVISOR_API_COMMAND} *)",
)


class SupervisorLaunch(BaseModel):
    preset_id: int = Field(gt=0, le=2**31 - 1, strict=True)
    scope_id: int = Field(gt=0, le=2**31 - 1, strict=True)
    provider: Literal["claude-code", "codex-cli"]
    model: str | None = Field(default=None, min_length=1, max_length=200)
    effort: str | None = None
    permission_mode: str | None = None  # None is the factory default
    confirm_external_stopped: bool = False

    @model_validator(mode="before")
    @classmethod
    def _drop_unknown_choices(cls, data: Any) -> Any:
        """Replace an unknown mode or effort with a marker. The launch refuses it, and no answer can repeat the input."""
        if not isinstance(data, dict):
            return data
        known = {"permission_mode": get_args(PermissionMode),
                 "effort": PROVIDER_REASONING_EFFORTS["claude-code"] + PROVIDER_REASONING_EFFORTS["codex-cli"]}
        return data | {name: _UNKNOWN_CHOICE for name, values in known.items()
                       if data.get(name) is not None and data[name] not in values}


class SupervisorModelOption(BaseModel):
    model: str
    slot_names: list[str]
    selectable: bool


class SupervisorLaunchOptions(BaseModel):
    default_model: str | None
    default_effort: str | None
    team_models: list[SupervisorModelOption]
    permission_modes: list[str]
    efforts: list[str]
    host_warning: str | None = None  # new work waits because of the host; the start can go on


class SupervisorRestart(BaseModel):
    mode: Literal["plain", "resume"]


class SupervisorSessionError(ValueError):
    def __init__(self, code: str, status: int = 409, failure_code: str | None = None):
        super().__init__(code)
        self.code = code
        self.status = status
        # The launch step that failed (#2564). Optional, so a client that reads only `detail` is unchanged.
        self.failure_code = failure_code


class Spawner(Protocol):
    def spawn_session(self, provider_id: str, options: SpawnCommandOptions, **kwargs: Any) -> dict: ...
    def kill_session(self, session_name: str, *, supervisor: bool) -> dict: ...


def require_user(principal: Principal | None) -> Principal:
    if not isinstance(principal, Principal) or principal.credential != "session":
        raise SupervisorSessionError("signin_required", 403)
    return principal


async def _select_owned_actor(db: AsyncSession, user_id: int, preset_id: int | None) -> MailExternalActor | None:
    return await db.scalar(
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


async def _owned_actor(db: AsyncSession, user_id: int, preset_id: int) -> MailExternalActor:
    actor = await _select_owned_actor(db, user_id, preset_id)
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


def _still_bound(team: AgentTeamPreset, actor: MailExternalActor | None, user_id: int) -> bool:
    """True while the team is tied to this Supervisor of the user. A restart needs it."""
    return (actor is not None and actor.owner_user_id == user_id and actor.revoked_at is None
            and team.supervisor_actor_id == actor.id and team.supervisor_binding_source == "team")


async def _reserve(
    db: AsyncSession, principal: Principal, request: SupervisorLaunch, recording_actor: dict,
    *, replacement_actor_id: int | None, resume_id: str | None, resume_revision: int | None, proven: set[tuple],
    setup_expectations: "SetupExpectation | None" = None, setup_probe: PaneProbe = PaneProbe(),
) -> tuple[SupervisorSession, TeamGithubScope, str, int | None]:
    await serialize_policy_write(db)
    scope = await _authorized_scope(db, principal, request)
    mode = await _check_launch_choices(db, request)
    team = await db.get(AgentTeamPreset, request.preset_id, populate_existing=True)
    if setup_expectations is not None:
        from app.services.factory_setup.supervisor import check_reservation

        actor = await check_reservation(db, principal, request, setup_expectations, setup_probe)
    elif replacement_actor_id is None:
        actor = await _owned_actor(db, principal.user_id, request.preset_id)
    else:
        actor = await db.get(MailExternalActor, replacement_actor_id, populate_existing=True)
        if not _still_bound(team, actor, principal.user_id):  # the session that this one replaces has ended
            raise SupervisorSessionError("supervisor_restart_unbound")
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
    if any(_end_evidence(old) not in proven for old in await ended_without_stop(db, actor_id=actor.id)):
        raise SupervisorSessionError("supervisor_end_unproven")

    record = SupervisorSession(
        actor_id=actor.id, owner_user_id=principal.user_id, preset_id=request.preset_id,
        scope_id=request.scope_id, provider=request.provider, model=request.model, effort=request.effort,
        permission_mode=mode,
        # A resumed conversation keeps the rules it was started with, so it also keeps their number, or none.
        chat_revision=CHAT_REVISION if resume_id is None else resume_revision,
    )
    db.add(record)
    try:
        await db.flush()
    except IntegrityError as exc:
        reason = str(exc.orig)
        if "uix_supervisor_session_active_actor" in reason or "UNIQUE constraint failed: supervisor_sessions.actor_id" in reason:
            raise SupervisorSessionError("supervisor_session_active") from None
        raise
    record.tmux_session = session_name(record)
    if resume_id is not None:
        record.launch_mode = "resume"
        record.harness_session_id = resume_id
    elif request.provider == "claude-code":
        record.harness_session_id = str(uuid4())
    binding_version = None
    if team.supervisor_actor_id != actor.id or team.supervisor_binding_source != "team":
        expected = {} if setup_expectations is None else {
            "expected_binding_version": setup_expectations[0].supervisor.expected_binding_version,
            "expected_team_context_key": setup_expectations[1].team_context_key,
        }
        applied = await binding.apply_binding(
            db, request.preset_id, actor_id=actor.id, grace_seconds=None, set_grace=False,
            recording_actor=recording_actor, reason="supervisor_session_launch", **expected,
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


def _provider_slots(preset_id: int, provider: str):
    return (
        select(AgentTeamSlot)
        .where(AgentTeamSlot.preset_id == preset_id, AgentTeamSlot.provider == provider)
        .order_by(AgentTeamSlot.id)
    )


def _configured_model(options: dict) -> str | None:
    model = options.get("model") or options.get("bedrock_model")
    return model if isinstance(model, str) and model else None


def _launch_configuration(options: dict, provider: str) -> tuple[str, dict[str, str]] | None:
    platform = options.get("platform") or "anthropic"
    try:
        # Compare the same platform settings the spawner applies, without returning them to the client.
        return platform, build_platform_env(
            platform, region=options.get("aws_region"), aws_profile=options.get("aws_profile"), provider_id=provider,
        )
    except (AttributeError, ValueError):
        # Invalid legacy configuration cannot establish a compatible explicit choice.
        return None


async def _team_launch_options(
    db: AsyncSession, preset_id: int, provider: str,
) -> tuple[dict, list[SupervisorModelOption], set[str]]:
    rows = (await db.execute(_provider_slots(preset_id, provider).with_only_columns(
        AgentTeamSlot.display_name, AgentTeamSlot.enabled, AgentTeamSlot.launch_options,
    ))).all()
    # The first enabled slot supplies defaults even if it has no configured model.
    configured = next((options or {} for _, enabled, options in rows if enabled), {})
    default_configuration = _launch_configuration(configured, provider)
    models: dict[str, SupervisorModelOption] = {}
    disabled_matches: dict[str, bool] = {}
    for name, enabled, slot_options in rows:
        options = slot_options or {}
        model = _configured_model(options)
        if model is None:
            continue
        # An explicit model uses the default slot's platform settings. Any matching slot makes this model usable.
        matches = default_configuration is not None and _launch_configuration(options, provider) == default_configuration
        if enabled:
            option = models.setdefault(model, SupervisorModelOption(model=model, slot_names=[], selectable=False))
            option.slot_names.append(name)
            option.selectable = option.selectable or matches
        else:
            disabled_matches[model] = disabled_matches.get(model, False) or matches
    # Enabled choices take priority. Disabled-only IDs remain compatible with existing explicit requests when they
    # match the inherited settings, but they never appear in the model list.
    incompatible = {model for model, matches in disabled_matches.items() if model not in models and not matches}
    incompatible.update(model for model, option in models.items() if not option.selectable)
    return configured, list(models.values()), incompatible


def _require_compatible_model(model: str | None, incompatible: set[str]) -> None:
    if model is not None and model in incompatible:
        raise SupervisorSessionError("supervisor_model_incompatible")


def _allowed_mode(requested: str | None) -> str:
    """The mode a launch gets. The setting decides which ones are allowed."""
    if requested is not None and requested not in get_args(PermissionMode):
        raise SupervisorSessionError("supervisor_permission_mode_unknown", 422)
    allowed = listed_permission_modes(settings.supervisor_permission_modes)
    mode = requested or allowed[0]
    if mode not in allowed:
        raise SupervisorSessionError("supervisor_permission_mode_not_allowed")
    return mode


async def _check_launch_choices(db: AsyncSession, request: SupervisorLaunch) -> str:
    """Refuse a model, an effort or a mode that this launch cannot have. Returns the mode."""
    configured, _, incompatible = await _team_launch_options(db, request.preset_id, request.provider)
    _require_compatible_model(request.model, incompatible)
    effort = request.effort or configured.get("reasoning_effort")
    if effort and effort not in PROVIDER_REASONING_EFFORTS[request.provider]:
        raise SupervisorSessionError("supervisor_effort_unknown", 422)
    return _allowed_mode(request.permission_mode)


async def launch_options(
    db: AsyncSession, principal: Principal, preset_id: int, provider: str,
) -> SupervisorLaunchOptions:
    if not await is_active_team_director(db, preset_id, principal.user_id):
        raise SupervisorSessionError("not_team_director", 403)
    configured, models, _ = await _team_launch_options(db, preset_id, provider)
    effort = configured.get("reasoning_effort")
    return SupervisorLaunchOptions(
        default_model=_configured_model(configured),
        default_effort=effort if isinstance(effort, str) and effort else None,
        team_models=models,
        permission_modes=listed_permission_modes(settings.supervisor_permission_modes),
        efforts=list(PROVIDER_REASONING_EFFORTS[provider]),
        host_warning=github_dispatch_service.host_warning(),
    )


def _codex_mail_proof(checkout: str, action: str) -> tuple[str, ...]:
    script = str(Path(shim_path()).with_name("codex_mail_check.py"))
    return (sys.executable, "-I", script, checkout, MCP_SERVER_NAME, json.dumps(codex_mail_launch()[1]), action)


def _mode_options(provider: str, mode: str | None, directory: str) -> dict[str, Any]:
    """The launch options of a recorded permission mode. A session without one, from before v4.7, asks."""
    if mode == "full_access":
        return {"skip_permissions" if provider == "claude-code" else "dangerously_bypass_approvals_and_sandbox": True}
    if mode != "unattended":
        return {"ask_permissions": True}
    if provider != "claude-code":
        proof = _codex_mail_proof(directory, "start")
        return {"unattended": UnattendedLaunch(codex_mail=codex_mail_launch()[0], codex_proof=proof)}
    mcp_config, hooks = claude_launch_config()
    return {"unattended": UnattendedLaunch(CLAUDE_UNATTENDED_TOOLS, mcp_config, hooks)}


def _prove_codex_mail(checkout: str) -> None:
    """Refuse the launch unless Codex will start the factory's own Mail server, whose tools the launch approves."""
    options, expected = codex_mail_launch()
    # The launcher adds the last option itself.
    options += ("--config", f"mcp_servers.{MCP_SERVER_NAME}.env_vars={json.dumps(expected['transport']['env_vars'])}")
    command = shlex.join([*_codex_mail_proof(checkout, "check"), "codex", *options])
    # Runs with the user and home of the launch. The new pane can have another PATH, so it checks again.
    try:
        result = subprocess.run(
            [*supervisor_tmux_command(), "start-server", ";", "run-shell", command.replace("#", "##")],
            capture_output=True, timeout=45, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        result = None
    if result is None or result.returncode != 10:  # codex_mail_check.PROVEN
        raise SupervisorSessionError("supervisor_mail_server_unproven")


async def _launch_options(db: AsyncSession, record: SupervisorSession, directory: str) -> SpawnCommandOptions:
    configured, _, incompatible = await _team_launch_options(db, record.preset_id, record.provider)
    _require_compatible_model(record.model, incompatible)
    return SpawnCommandOptions(
        directory=directory, mode=record.launch_mode, session_id=record.harness_session_id,
        model=record.model or configured.get("model"),
        reasoning_effort=record.effort or configured.get("reasoning_effort"),
        platform=configured.get("platform") or "anthropic",
        aws_region=configured.get("aws_region"),
        aws_profile=configured.get("aws_profile"),
        bedrock_model=configured.get("bedrock_model") if not record.model and not configured.get("model") else None,
        instructions=charter(record.provider, record.permission_mode, SUPERVISOR_API_COMMAND),
        **_mode_options(record.provider, record.permission_mode, directory),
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
                      "slot_model": record.model, "supervisor_status": record.state,
                      "permission_mode": record.permission_mode},
    )


async def _record_failure(
    db: AsyncSession, session_id: int, version: int | None, actor: dict, code: str, *, definite: bool,
) -> None:
    await db.rollback()
    await serialize_policy_write(db)
    record = await db.get(SupervisorSession, session_id, populate_existing=True)
    if record.state != "starting" or record.ended_at is not None:
        await db.commit()
        return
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


async def _cleanup_observed_spawn(spawner: Spawner, name: str, identity: tuple[str, int, str, str],
                                 probe: PaneProbe) -> bool:
    """After an unlocked observation, signal only the original proved pane."""
    pane, pid, start, boot = identity

    def observe() -> tuple[bool, bool]:
        current_boot = probe.boot_id()
        if current_boot and current_boot != boot:
            return True, False
        panes = probe.panes()
        matches = probe.process_matches(pid, start)
        return (bool(current_boot) and name not in panes and not matches,
                current_boot == boot and panes.get(name) == [(pane, pid)] and matches)

    try:
        ended, proved = await asyncio.to_thread(observe)
    except OSError:
        return False
    return ended or (proved and await _cleanup_spawn(spawner, name))


def _failure_code(step: str, exc: Exception) -> str | None:
    if step == "trust":
        return "supervisor_trust_busy" if isinstance(exc, AgentConfigBusy) else "supervisor_trust_refused"
    return {
        "checkout": "supervisor_checkout_failed", "mail": "supervisor_mail_unavailable", "spawn": "supervisor_spawn_failed",
    }.get(step)


def _loggable_code(exc: Exception) -> str:
    code = None
    if isinstance(exc, AgentConfigError):
        code = exc.code
    elif isinstance(exc, GithubWorkspaceError):
        code = exc.block_code
    return code if code in _LOGGABLE_CODES else "none"


async def launch(
    db: AsyncSession, principal: Principal, request: SupervisorLaunch, *, spawner: Spawner = spawn,
    probe: PaneProbe = PaneProbe(), replacement_actor_id: int | None = None, resume_id: str | None = None,
    resume_checkout: str | None = None, resume_revision: int | None = None,
    setup_expectations: "SetupExpectation | None" = None,
) -> SupervisorSession:
    require_user(principal)
    actor = audit.derive_actor(actor_kind="operator")
    try:
        proven = await _proven_ends(db, principal.user_id, probe)
        record, scope, display_name, version = await _reserve(
            db, principal, request, actor, replacement_actor_id=replacement_actor_id, resume_id=resume_id,
            resume_revision=resume_revision, proven=proven, setup_expectations=setup_expectations, setup_probe=probe,
        )
    except Exception:
        await db.rollback()
        raise

    session_id, name, reserved_actor_id = record.id, record.tmux_session, record.actor_id
    spawned = None
    setup_failure = None
    observed_identity = None
    identity_current = True
    step = "terminal"
    try:
        if (problem := await asyncio.to_thread(supervisor_tmux_problem)) is not None:
            raise SupervisorSessionError(problem)
        step = "checkout"
        scope_identity = _scope_identity(scope)
        checkout_options = {}
        if setup_expectations is not None:
            from app.services.factory_setup.supervisor import materialize_worktree

            plan, _ = setup_expectations
            checkout_options = {"setup_expected": materialize_worktree(plan.supervisor, record.actor_id),
                                "setup_base_commit": plan.base_commit}
        checkout = await github_workspace_service.prepare_supervisor_checkout(
            scope, record.actor_id, actor_display_name=display_name, **checkout_options,
        )
        if resume_id is not None and str(checkout) != resume_checkout:
            raise SupervisorSessionError("supervisor_resume_unverified")
        trust_prepared = None
        step = "trust"
        if setup_expectations is None and uses_agent_config(record.provider):
            trust_prepared = await asyncio.to_thread(
                prepare_workspace_trust_via_helper, record.provider, str(checkout),
            )
        await github_workspace_service.prepare_supervisor_git_trust(scope, checkout)
        step = "mail"
        await ensure_supervisor_mail(record.provider)
        if (record.provider, record.permission_mode) == ("codex-cli", "unattended"):
            await asyncio.to_thread(_prove_codex_mail, str(checkout))
        step = "recheck"
        # Recheck launch authority after the provider and checkout are prepared.
        await serialize_policy_write(db)
        await db.refresh(record)
        if record.state != "starting" or record.ended_at is not None:
            raise SupervisorSessionError("supervisor_launch_context_changed")
        await _recheck_launch_context(db, principal, request, record.actor_id, scope_identity)
        if setup_expectations is not None:
            from app.services.factory_setup.supervisor import check_launch_after_reserve, prepare_setup_trust

            await check_launch_after_reserve(db, principal, setup_expectations, record, version, reserved_actor_id)
            step = "trust"
            trust_prepared = await prepare_setup_trust(plan, record.actor_id, str(checkout))
            step = "recheck"
            if trust_prepared is not None:
                await check_launch_after_reserve(db, principal, setup_expectations, record, version, reserved_actor_id)
        options = await _launch_options(db, record, str(checkout))
        step = "spawn"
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
        started = datetime.now(timezone.utc).replace(tzinfo=None)
        if setup_expectations is not None:
            from app.services.factory_setup.supervisor import SetupSupervisorError, record_supervisor_success, setup_screen_failure

            # Keep the starting reservation and exact pane identity durable. No database transaction
            # stays open while the terminal is observed.
            observed_identity = (record.pane_id, record.pane_pid, record.pane_proc_start, record.boot_id)
            identity_current = False
            await db.commit()
            setup_failure = await setup_screen_failure(record, probe, wait=True)
            await serialize_policy_write(db)
            await db.refresh(record)
            identity_current = (
                (record.pane_id, record.pane_pid, record.pane_proc_start, record.boot_id) == observed_identity
                and record.tmux_session == name and record.actor_id == reserved_actor_id
                and (record.owner_user_id, record.preset_id, record.scope_id, record.checkout_path) == (
                    principal.user_id, request.preset_id, request.scope_id, str(checkout))
                and (record.provider, record.permission_mode, record.model, record.effort) == (
                    request.provider, request.permission_mode, options.model or options.bedrock_model, options.reasoning_effort)
            )
            if not identity_current or record.state != "starting" or record.ended_at is not None:
                raise SetupSupervisorError("setup_supervisor_changed")
            await _recheck_launch_context(db, principal, request, reserved_actor_id, scope_identity)
            await check_launch_after_reserve(db, principal, setup_expectations, record, version, reserved_actor_id)
            if not await asyncio.to_thread(_proved_pane, record, probe):
                raise SetupSupervisorError("setup_supervisor_unready")
        record.state = "running"
        record.started_at = started
        record.verified_at = started if setup_expectations is None else datetime.now(timezone.utc).replace(tzinfo=None)
        await _audit_launch(db, record, actor, "succeeded")
        if setup_expectations is not None and setup_failure is None:
            await record_supervisor_success(db, principal, setup_expectations, record.actor_id)
        await db.commit()
    except Exception as exc:
        if observed_identity is not None:
            cleaned = await _cleanup_observed_spawn(spawner, name, observed_identity, probe)
            definite = cleaned and identity_current
        elif spawned is not None:
            definite = spawned.get("session_name") == name and await _cleanup_spawn(spawner, name)
        else:
            definite = not (isinstance(exc, spawn.SpawnSessionError) and exc.outcome_uncertain)
        code = "supervisor_launch_failed"
        failure_code = None
        if isinstance(exc, SupervisorSessionError):
            code = exc.code
        else:
            failure_code = _failure_code(step, exc)
            if isinstance(exc, GithubWorkspaceError):
                code = exc.block_code
        if not definite:
            code, failure_code = "supervisor_launch_unconfirmed", None
        # Only fixed names: the exception text can hold paths or secrets, so it is never logged.
        logger.warning(
            "Supervisor launch failed: session=%s step=%s exception=%s code=%s response=%s failure_code=%s",
            session_id, step, type(exc).__qualname__, _loggable_code(exc), code, failure_code or "none",
        )
        await _record_failure(db, session_id, version, actor, code, definite=definite)
        if isinstance(exc, SupervisorSessionError) and definite:
            raise
        raise SupervisorSessionError(code, failure_code=failure_code) from None
    if setup_failure is not None:
        from app.services.factory_setup.supervisor import SetupSupervisorError

        # Keep the proved live pane for the owner's answer. The setup step is incomplete.
        raise SetupSupervisorError(setup_failure)
    return record


class HarnessRecords:
    def claude_session_exists(self, checkout: str, session_id: str) -> bool:
        projects = (resolve_scope_user(None).home / ".claude" / "projects").resolve()
        record = projects / claude_project_folder(Path(checkout).resolve()) / f"{session_id}.jsonl"
        return record.resolve() == record and record.is_file()


def session_name(record: SupervisorSession) -> str:
    return f"{SUPERVISOR_SESSION_PREFIX}{record.actor_id}-{record.id}"


def pane_matches(
    record: SupervisorSession, probe: PaneProbe, panes: dict[str, list[tuple[str, int]]], boot_id: str,
) -> bool:
    name = session_name(record)
    pid = record.pane_pid
    return (
        record.tmux_session == name
        and pid is not None and pid > 0
        and panes.get(name) == [(record.pane_id, pid)]
        and record.boot_id == boot_id
        and bool(record.pane_proc_start)
        and probe.process_matches(pid, record.pane_proc_start)
    )


def _proved_pane(record: SupervisorSession, probe: PaneProbe) -> bool:
    try:
        return pane_matches(record, probe, probe.panes(), probe.boot_id())
    except OSError:
        return False


def _observe(probe: PaneProbe) -> tuple[str, dict[str, list[tuple[str, int]]] | None] | None:
    """The boot id and the panes. The panes are None when tmux cannot answer, the whole when the boot id is unknown."""
    try:
        boot = probe.boot_id()
    except OSError:
        return None
    try:
        return boot, probe.panes()
    except OSError:
        return boot, None


def _has_ended(record: SupervisorSession, probe: PaneProbe, observed: tuple | None) -> bool:
    if record.ended_at is None or observed is None:
        return False
    boot, panes = observed
    if record.boot_id and record.boot_id != boot:
        return True
    if panes is None or session_name(record) in panes:
        return False
    if record.pane_pid is None:  # the launch never got a pane
        return True
    try:
        return bool(record.pane_proc_start) and not probe.process_matches(record.pane_pid, record.pane_proc_start)
    except OSError:
        return False


def prove_ended(record: SupervisorSession, *, probe: PaneProbe) -> bool:
    """True when the recorded process cannot be running. Reads only; signals nothing."""
    return _has_ended(record, probe, _observe(probe))


def _end_evidence(record: SupervisorSession) -> tuple:
    """What a proof was made for. A session that changes afterwards needs a new proof."""
    return record.id, record.state, record.ended_at, record.boot_id, record.pane_pid, record.pane_proc_start


async def _proven_ends(db: AsyncSession, user_id: int, probe: PaneProbe) -> set[tuple]:
    """The user's sessions that ended without a stop and whose process is gone. One reading serves all of them."""
    records = await ended_without_stop(db, owner_user_id=user_id)
    # No transaction stays open while tmux answers, and the policy lock is taken afterwards.
    await db.commit()
    if not records:
        return set()

    def prove() -> set[tuple]:
        observed = _observe(probe)
        return {_end_evidence(record) for record in records if _has_ended(record, probe, observed)}

    return await asyncio.to_thread(prove)


async def is_admin_without_phone(db: AsyncSession, principal: Principal) -> bool:
    """An active admin with a live sign-in that is not a phone: a phone's consent covers only its user's own Supervisor.

    The caller holds the policy lock, and may have waited for it. The row locks keep a sign-out and a change of the
    role out until the commit: the user's row first, then the session, as every other request does.
    """
    user_id = principal.user_id
    await db.execute(select(FactoryUser.id).where(FactoryUser.id == user_id).with_for_update(key_share=True))
    session = (await db.execute(select(*SESSION_END_COLUMNS).where(
        UserSession.id == principal.session_id, UserSession.user_id == user_id,
    ).with_for_update(key_share=True))).one_or_none()
    return (session is not None and session.client != "mobile" and await is_active_admin(db, user_id)
            and not session_has_ended(session, datetime.utcnow()))


async def _owned_session(
    db: AsyncSession, principal: Principal, session_id: int, *, to_stop: bool = False,
) -> SupervisorSession:
    """The caller's own session. ``to_stop``: also any session for the emergency key and for an admin."""
    emergency = to_stop and principal.credential == "emergency_key"
    if not emergency:
        require_user(principal)
    await serialize_policy_write(db)
    record = await db.get(SupervisorSession, session_id, populate_existing=True)
    if record is None:
        raise SupervisorSessionError("supervisor_session_missing", 404)
    if not emergency and record.owner_user_id != principal.user_id:
        if not (to_stop and await is_admin_without_phone(db, principal)):
            raise SupervisorSessionError("supervisor_session_not_owner", 403)
    return record


async def audit_lifecycle(
    db: AsyncSession, record: SupervisorSession, event: str, actor: dict, reason: str | None = None,
) -> None:
    await audit.record_event(
        db, event_kind=f"supervisor_session.{event}", source="supervisor_sessions",
        occurred_at=datetime.now(timezone.utc), actor=actor, team_preset_id=record.preset_id,
        scope_id=record.scope_id, sanitized_reason=reason,
        after_values={"supervisor_actor_id": record.actor_id, "supervisor_status": record.state},
    )


async def stop_record(
    db: AsyncSession, record: SupervisorSession, actor: dict, *, probe: PaneProbe, spawner: Spawner,
    reason: str = "owner_stop", admin_id: int | None = None,
) -> SupervisorSession:
    """Stop a locked record. Persist revocation, and the admin who stops it, before signaling the verified pane."""
    if record.state == "stopped":
        return record
    if record.state not in ("running", "stopping"):
        raise SupervisorSessionError("supervisor_identity_unproven")
    name = session_name(record)
    if record.state == "stopping" and record.end_reason == "stop_waiting_for_pane":
        try:
            if name not in await asyncio.to_thread(probe.panes):
                return await _finish_stop(db, record, actor, reason)
        except OSError:
            return record
    if not await asyncio.to_thread(_proved_pane, record, probe):
        raise SupervisorSessionError("supervisor_identity_unproven")

    if record.state == "running":
        record.state = "stopping"
        record.end_reason = None
        record.stopped_by_admin_id = admin_id
        await writer.release_for_session(db, record, now=datetime.utcnow(), actor=actor)
        access_revocation.recheck_after_commit(db)
        await audit_lifecycle(db, record, "stop_requested", actor, reason)
        await db.commit()
        await serialize_policy_write(db)
        await db.refresh(record)
        if record.state != "stopping":
            return record
        if not await asyncio.to_thread(_proved_pane, record, probe):
            raise SupervisorSessionError("supervisor_identity_unproven")

    try:
        result = await asyncio.to_thread(spawner.kill_session, name, supervisor=True)
        if result.get("killed") is True:
            record.end_reason = "stop_waiting_for_pane"
            if name not in await asyncio.to_thread(probe.panes):
                return await _finish_stop(db, record, actor, reason)
    except OSError:
        pass
    await db.commit()
    return record


async def _finish_stop(
    db: AsyncSession, record: SupervisorSession, actor: dict, reason: str,
) -> SupervisorSession:
    record.state = "stopped"
    record.ended_at = datetime.utcnow()
    record.end_reason = "stopped"
    await writer.release_for_session(db, record, now=record.ended_at, actor=actor)
    access_revocation.recheck_after_commit(db)
    await audit_lifecycle(db, record, "stop", actor, reason)
    await db.commit()
    if record.stopped_by_admin_id is not None:
        await _tell_owner(db, record)
    return record


async def _tell_owner(db: AsyncSession, record: SupervisorSession) -> None:
    """After the commit and in a session of its own, so a failure leaves the stop and the caller's session alone."""
    from app.services.conversation.notices import tell_admin_stop

    try:
        async with AsyncSession(db.bind, autoflush=False, expire_on_commit=False) as own, own.begin():
            await tell_admin_stop(own, record.actor_id, now=datetime.utcnow())
    except Exception as exc:
        logger.warning("Supervisor stop notice failed (%s)", type(exc).__name__)


async def stop(
    db: AsyncSession, principal: Principal, session_id: int, *,
    probe: PaneProbe = PaneProbe(), spawner: Spawner = spawn,
) -> SupervisorSession:
    record = await _owned_session(db, principal, session_id, to_stop=True)
    admin_id = None
    if principal.credential == "emergency_key":
        reason = "break_glass"
    elif record.owner_user_id == principal.user_id:
        reason = "owner_stop"
    else:
        reason, admin_id = "admin_stop", principal.user_id
    actor = audit.derive_actor(actor_kind="operator", via=principal.via)
    return await stop_record(db, record, actor, probe=probe, spawner=spawner, reason=reason, admin_id=admin_id)


def _verified_resume(record: SupervisorSession, records: HarnessRecords) -> str:
    session_id = record.harness_session_id
    try:
        # The launch compares the checkout, so without a recorded one no resume can follow.
        if session_id and record.checkout_path and str(UUID(session_id)) == session_id:
            if record.provider == "codex-cli":
                return session_id
            if (record.provider == "claude-code"
                    and records.claude_session_exists(record.checkout_path, session_id)):
                return session_id
    except (OSError, ValueError, LookupError):
        pass
    raise SupervisorSessionError("supervisor_resume_unverified")


async def restart_hints(
    db: AsyncSession, user_id: int, sessions: list[SupervisorSession], *, records: HarnessRecords = HarnessRecords(),
) -> dict[int, tuple[bool, bool]]:
    """For each session that its owner may restart: True, and whether a resume can follow.

    Only hints from the recorded state. They never ask tmux: the restart itself proves and checks everything again.
    """
    bound = {tuple(row) for row in await db.execute(
        select(AgentTeamPreset.id, MailExternalActor.id)
        .join(MailExternalActor, MailExternalActor.id == AgentTeamPreset.supervisor_actor_id)
        .join(TeamDirector, TeamDirector.preset_id == AgentTeamPreset.id)
        .where(AgentTeamPreset.supervisor_binding_source == "team", MailExternalActor.owner_user_id == user_id,
               MailExternalActor.revoked_at.is_(None), TeamDirector.user_id == user_id)
    )}
    restartable = [
        record for record in sessions
        if record.owner_user_id == user_id and (record.preset_id, record.actor_id) in bound
        and (record.state in ("running", "stopped") or record.state in ENDED_WITHOUT_STOP and record.ended_at is not None)
    ]

    def can_resume(record: SupervisorSession) -> bool:
        try:
            return bool(_verified_resume(record, records))
        except SupervisorSessionError:
            return False

    return await asyncio.to_thread(lambda: {record.id: (True, can_resume(record)) for record in restartable})


async def restart(
    db: AsyncSession, principal: Principal, session_id: int, request: SupervisorRestart, *,
    probe: PaneProbe = PaneProbe(), spawner: Spawner = spawn, records: HarnessRecords = HarnessRecords(),
) -> SupervisorSession:
    record = await _owned_session(db, principal, session_id)
    payload = SupervisorLaunch(
        preset_id=record.preset_id, scope_id=record.scope_id, provider=record.provider,
        model=record.model, effort=record.effort, permission_mode=record.permission_mode or OLD_SESSION_MODE,
    )
    await _authorized_scope(db, principal, payload)
    await _check_launch_choices(db, payload)
    team = await db.get(AgentTeamPreset, record.preset_id, populate_existing=True)
    if not _still_bound(team, await db.get(MailExternalActor, record.actor_id, populate_existing=True), principal.user_id):
        raise SupervisorSessionError(
            "supervisor_launch_context_changed" if record.ended_at is None else "supervisor_restart_unbound")
    resume_id = await asyncio.to_thread(_verified_resume, record, records) if request.mode == "resume" else None
    actor = audit.derive_actor(actor_kind="operator", via=principal.via)
    actor_id, checkout, revision = record.actor_id, record.checkout_path, record.chat_revision
    if record.state in ENDED_WITHOUT_STOP:
        # Nothing is stopped here, so no lock is needed. The launch checks and proves everything again.
        await db.commit()
        if not await asyncio.to_thread(prove_ended, record, probe=probe):
            raise SupervisorSessionError("supervisor_end_unproven")
    else:
        stopped = await stop_record(db, record, actor, probe=probe, spawner=spawner, reason="owner_restart")
        if stopped.state != "stopped":
            raise SupervisorSessionError("supervisor_stop_pending")
    # Release the lock also when restarting a previously stopped record.
    await db.commit()
    return await launch(db, principal, payload, spawner=spawner, probe=probe, replacement_actor_id=actor_id,
                        resume_id=resume_id, resume_checkout=checkout, resume_revision=revision)


async def mark_lost(
    db: AsyncSession, record: SupervisorSession, now: datetime, reason: str, actor: dict, *,
    hold_reservation: bool = False,
) -> None:
    record.state = "lost"
    record.ended_at = None if hold_reservation else now
    record.end_reason = reason
    record.verified_at = None
    await writer.release_for_session(db, record, now=now, actor=actor)
    access_revocation.recheck_after_commit(db)
    await audit_lifecycle(db, record, "lost", actor, reason)


async def _stop_committed_removal(user_id: int) -> None:
    try:
        async with database.AsyncSessionLocal() as db:
            user = await db.get(FactoryUser, user_id)
            if user is not None and user.removed_at is not None:
                await stop_owned_sessions(db, user_id)
    except Exception as exc:
        # Reconciliation can recover a committed removal after this task fails.
        logger.warning("Supervisor cleanup after user removal failed (%s)", type(exc).__name__)


def _after_removal_commit(session: Session) -> None:
    transaction = session.get_nested_transaction() or session.get_transaction()
    pending = session.info[_PENDING_REMOVALS]
    users = pending.pop(transaction, set())
    if transaction is not None and transaction.parent is not None:
        pending.setdefault(transaction.parent, set()).update(users)
        return
    for user_id in users:
        task = asyncio.create_task(_stop_committed_removal(user_id))
        _removal_tasks.add(task)
        task.add_done_callback(_removal_tasks.discard)


def _after_removal_transaction_end(session: Session, transaction: SessionTransaction) -> None:
    session.info[_PENDING_REMOVALS].pop(transaction, None)


def stop_owned_sessions_after_commit(db: AsyncSession, user_id: int) -> None:
    """Let the caller own revocation's transaction, then use a fresh session to stop panes."""
    session = db.sync_session
    if _PENDING_REMOVALS not in session.info:
        session.info[_PENDING_REMOVALS] = {}
        event.listen(session, "after_commit", _after_removal_commit)
        event.listen(session, "after_transaction_end", _after_removal_transaction_end)
    transaction = session.get_nested_transaction() or session.get_transaction() or session.begin()
    session.info[_PENDING_REMOVALS].setdefault(transaction, set()).add(user_id)


async def stop_owned_sessions(
    db: AsyncSession, user_id: int, *, probe: PaneProbe = PaneProbe(), spawner: Spawner = spawn,
) -> None:
    """Run after user removal commits, with no remaining user authority."""
    active = ("running", "stopping")
    session_ids = (await db.scalars(select(SupervisorSession.id).where(
        SupervisorSession.owner_user_id == user_id, SupervisorSession.state.in_(active),
    ).order_by(SupervisorSession.id))).all()
    await db.commit()
    actor = audit.derive_actor(actor_kind="system")
    for session_id in session_ids:
        await serialize_policy_write(db)
        session = await db.get(SupervisorSession, session_id, populate_existing=True)
        if session is None or session.state not in active:
            await db.commit()
            continue
        await stop_removed_record(db, session, actor, probe=probe, spawner=spawner)


async def stop_removed_record(
    db: AsyncSession, record: SupervisorSession, actor: dict, *, probe: PaneProbe, spawner: Spawner,
) -> None:
    from app.services.operations_health_service import operations_health_service

    try:
        await stop_record(db, record, actor, probe=probe, spawner=spawner, reason="user_removed")
    except SupervisorSessionError as exc:
        if exc.code != "supervisor_identity_unproven":
            raise
        await mark_lost(db, record, datetime.utcnow(), "supervisor_stop_unproven", actor)
        await operations_health_service.record_supervisor_session_finding(
            db, session_id=record.id, scope_id=record.scope_id, code="supervisor_stop_unproven",
        )
