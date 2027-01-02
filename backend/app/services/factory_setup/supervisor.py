"""Resolve and apply the Supervisor facts of an approved factory setup."""

import asyncio
import os
import subprocess
from pathlib import Path
from typing import TypeAlias

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import listed_permission_modes, settings
from app.models.database import AgentTeamPreset, MailExternalActor, SupervisorSession, TeamGithubScope
from app.services import agent_team_supervisor_service as binding, factory_audit_service as audit
from app.services.factory_supervisor import read_factory_supervisor
from app.services.github_workspace_service import github_workspace_service
from app.services.principal import Principal
from app.services.supervisor_ownership import is_active_team_director
from app.services.supervisor_sessions import service
from app.services.supervisor_sessions.chat_screen import read_chat_screen
from app.services.supervisor_sessions.tmux import PaneProbe, supervisor_tmux_command
from app.services.team_workspace_trust import native_user, prepare_workspace_trust
from app.services.team_directors_service import serialize_policy_write
from app.services.providers.codex_cli import get_codex_home
from app.utils.path_utils import get_claude_user_config_file
from .contracts import (
    BindSupervisor, ComputerChange, DirectoryIdentity, ExistingCheckout, FirstSupervisor, SetupAuditRecord, SupervisorWorktree,
)
from .plan import SetupPlan, plan_hash
from .team import SetupTeamError, _check_scope, _require_admin, _roster, record_setup_event
from .preflight import Check, SupervisorResolution, check_checkout, codex_folder_trusted, setup_environment, setup_layout_check, approved_permission_mode, _matching_origin


class SetupSupervisorError(service.SupervisorSessionError):
    """Fixed refusal codes for the setup runner."""


SetupExpectation: TypeAlias = tuple[SetupPlan, SetupAuditRecord]
_CHANGED = "setup_supervisor_changed"
_WORKTREE = "setup_supervisor_worktree_changed"
_TRUST_PENDING = "setup_supervisor_trust_pending"
_UNREADY = "setup_supervisor_unready"
_OTHER_TEAM = "setup_supervisor_other_team"
_SETUP_SCREEN_WAIT_SECONDS = 8.0
_SETUP_REMEDIES = {
    _TRUST_PENDING: "Open the Supervisor terminal and answer the trust question. Preview setup again.",
    _UNREADY: "Open the Supervisor terminal. Check its screen and preview setup again.",
    _OTHER_TEAM: "The Supervisor already serves another team. Ask it to propose this repository. Approve on the Supervisor page or in synth.",
}


async def setup_git(args: list[str], *, timeout: int = 5) -> tuple[int, str]:
    return await github_workspace_service._run_git(args, environment=setup_environment(), timeout=timeout)


async def _git(path: Path, *args: str) -> str:
    code, output = await setup_git(["-C", str(path), *args])
    if code:
        raise SetupSupervisorError(_WORKTREE)
    return output.removesuffix("\n")


def _folder(path: Path) -> DirectoryIdentity:
    info = path.stat()
    return DirectoryIdentity(device=info.st_dev, inode=info.st_ino)


async def observe_worktree(repo_path: str, owner: str, repo_name: str, actor_id: int | None) -> SupervisorWorktree:
    """Read exact worktree and branch facts without exposing Git output on failure."""
    try:
        return await _observe_worktree(repo_path, owner, repo_name, actor_id)
    except (OSError, ValueError, RuntimeError):
        pass
    raise SetupSupervisorError(_WORKTREE)


async def _observe_worktree(repo_path: str, owner: str, repo_name: str, actor_id: int | None) -> SupervisorWorktree:
    repo = Path(repo_path)
    root = repo.parent / "supervisors"
    name = str(actor_id) if actor_id is not None else "{actor_id}"
    path, branch = root / name, f"supervisor/{name}"
    if repo.resolve() != repo or root.is_symlink() or (root.exists() and not root.is_dir()) or path.is_symlink():
        raise SetupSupervisorError(_WORKTREE)
    absent = SupervisorWorktree(path=str(path), branch=branch, existing=False)
    if actor_id is None or not repo.exists():
        if path.exists():
            raise SetupSupervisorError(_WORKTREE)
        return absent
    code, _ = await setup_git(["-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"])
    if code not in (0, 1):
        raise SetupSupervisorError(_WORKTREE)
    commit = await _git(repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}") if code == 0 else None
    if not path.exists():
        return SupervisorWorktree(path=str(path), branch=branch, existing=False, branch_exists=code == 0, branch_commit=commit)
    common = await _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    git_dir = Path(await _git(path, "rev-parse", "--absolute-git-dir"))
    if (await _git(path, "rev-parse", "--show-toplevel") != str(path)
            or await _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir") != common
            or str(git_dir) == common or git_dir.resolve() != git_dir):
        raise SetupSupervisorError(_WORKTREE)
    fetch = await _git(path, "remote", "get-url", "--all", "origin")
    push = await _git(path, "remote", "get-url", "--push", "--all", "origin")
    if not _matching_origin(fetch, owner, repo_name) or not _matching_origin(push, owner, repo_name):
        raise SetupSupervisorError(_WORKTREE)
    ref_code, ref = await setup_git(["-C", str(path), "symbolic-ref", "--quiet", "--short", "HEAD"])
    if ref_code not in (0, 1):
        raise SetupSupervisorError(_WORKTREE)
    return SupervisorWorktree(path=str(path), branch=branch, existing=True, branch_exists=code == 0,
        branch_commit=commit, head_ref=ref.removesuffix("\n") if ref_code == 0 else None,
        head_commit=await _git(path, "rev-parse", "--verify", "HEAD^{commit}"),
        identity=ExistingCheckout(fetch_origin=fetch, push_origin=push, folder=_folder(path), git_folder=_folder(git_dir)))


def materialize_worktree(first: FirstSupervisor, actor_id: int) -> SupervisorWorktree:
    if first.actor_id is not None:
        return first.worktree
    worktree = first.worktree
    if (worktree.existing or worktree.branch_exists or Path(worktree.path).name != "{actor_id}"
            or worktree.branch != "supervisor/{actor_id}"):
        raise SetupSupervisorError(_WORKTREE)
    return worktree.model_copy(update={"path": str(Path(worktree.path).with_name(str(actor_id))),
                                       "branch": f"supervisor/{actor_id}"})


async def prepare_setup_trust(plan: SetupPlan, actor_id: int, checkout: str) -> bool | None:
    """Prepare only the folder trust change that the owner approved."""
    paths = [change.path for change in plan.computer_changes if change.kind == "folder_trust"]
    if not paths:
        return None
    first = plan.supervisor
    if not isinstance(first, FirstSupervisor):
        raise SetupSupervisorError(_CHANGED)
    expected = plan.checkout.path if plan.harness == "claude-code" else first.worktree.path
    worktree = materialize_worktree(first, actor_id)
    if paths != [expected] or checkout != worktree.path:
        raise SetupSupervisorError(_WORKTREE)
    directory = plan.checkout.path if plan.harness == "claude-code" else checkout
    try:
        user = await asyncio.to_thread(native_user, supervisor_tmux_command())
        if user.uid != os.geteuid():
            raise ValueError
        return await asyncio.to_thread(prepare_workspace_trust, plan.harness, directory,
                                       user=user, expected_workspace=directory)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise SetupSupervisorError("setup_supervisor_trust_failed") from None


async def check_worktree(scope, actor_id: int, expected: SupervisorWorktree, base_commit: str, *, prepared=False) -> None:
    actual = await observe_worktree(scope.repo_path, scope.repo_owner, scope.repo_name, actor_id)
    if not prepared or expected.existing:
        if actual != expected or (not expected.existing and expected.branch_exists and expected.branch_commit != base_commit):
            raise SetupSupervisorError(_WORKTREE)
    elif (not actual.existing or actual.path != expected.path or actual.branch != expected.branch
          or actual.head_ref != expected.branch or actual.head_commit != base_commit or actual.branch_commit != base_commit):
        raise SetupSupervisorError(_WORKTREE)


def _mode(provider: str, worktree: SupervisorWorktree, live_mode: str | None = None) -> str:
    trusted = provider != "codex-cli" or (worktree.existing and codex_folder_trusted(worktree.path))
    mode = approved_permission_mode(provider, trusted, live_mode)
    if mode is None:
        if not trusted and "ask" not in listed_permission_modes(settings.supervisor_permission_modes):
            raise SetupSupervisorError("setup_codex_trust_required")
        raise SetupSupervisorError("setup_supervisor_mode_changed")
    return mode


def _actor_owned(actor, user_id: int) -> bool:
    return (actor is not None and actor.owner_user_id == user_id and actor.revoked_at is None
            and actor.browser_user_id is None and actor.browser_admission is None)


async def _latest(db, actor_id: int):
    return await db.scalar(select(SupervisorSession).where(SupervisorSession.actor_id == actor_id)
                           .order_by(SupervisorSession.id.desc()).limit(1).execution_options(populate_existing=True))


async def _live(record, probe: PaneProbe) -> None:
    if record is None:
        raise SetupSupervisorError(_CHANGED)
    if record.state == "starting" and record.end_reason == "supervisor_launch_unconfirmed":
        raise SetupSupervisorError("setup_supervisor_uncertain")
    if record.state in ("starting", "stopping", "lost"):
        raise SetupSupervisorError(f"setup_supervisor_{record.state}")
    if record.state != "running" or record.ended_at is not None:
        raise SetupSupervisorError(_CHANGED)
    if not await asyncio.to_thread(service._proved_pane, record, probe):
        raise SetupSupervisorError("setup_supervisor_uncertain")


def _observe_setup_screen(record: SupervisorSession, probe: PaneProbe) -> str | None:
    # Never read an unproved pane, or use a capture after its identity changes.
    try:
        if not service._proved_pane(record, probe):
            return None
        screen = probe.capture_chat(record.pane_id)
        if screen is None or not service._proved_pane(record, probe):
            return None
    except OSError:
        return None
    shown = read_chat_screen(record.provider, screen)
    if shown.prompt == "trust":
        return _TRUST_PENDING
    if shown.kind in ("empty_input", "unsent_text") and shown.prompt is None:
        return "ready"
    if shown.kind == "prompt":
        return _UNREADY
    return None


async def setup_screen_failure(record: SupervisorSession, probe: PaneProbe, *, wait=False) -> str | None:
    """Require a proved usable screen. A pending question or unknown capture cannot complete setup."""
    try:
        async with asyncio.timeout(_SETUP_SCREEN_WAIT_SECONDS):
            while True:
                observed = await asyncio.to_thread(_observe_setup_screen, record, probe)
                if observed == "ready":
                    return None
                if observed is not None:
                    return observed
                if not wait:
                    break
                await asyncio.sleep(0.25)
    except TimeoutError:
        pass
    return _UNREADY


async def _require_setup_screen(record: SupervisorSession, probe: PaneProbe) -> None:
    if failure := await setup_screen_failure(record, probe):
        raise SetupSupervisorError(failure)


async def _source(db, owner_id, actor_id, session_id, source_team_id, probe):
    team = await db.get(AgentTeamPreset, source_team_id, populate_existing=True)
    actor = await db.get(MailExternalActor, actor_id, populate_existing=True)
    record = await db.get(SupervisorSession, session_id, populate_existing=True)
    latest = await _latest(db, actor_id)
    if (not _actor_owned(actor, owner_id) or team is None or team.supervisor_actor_id != actor_id
            or team.supervisor_binding_source != "team" or not await is_active_team_director(db, source_team_id, owner_id)
            or record is None or record.actor_id != actor_id or record.owner_user_id != owner_id
            or latest is None or latest.id != session_id):
        raise SetupSupervisorError(_CHANGED)
    await _live(record, probe)
    return team, record


async def resolve_proposing_supervisor(db, *, actor_id, session_id, source_team_id, owner_user_id,
                                        request, checkout, base_branch, base_commit, reused_records, probe=PaneProbe()):
    """Read the proposing actor's existing live binding for the approved preview."""
    try:
        team, _ = await _source(db, owner_user_id, actor_id, session_id, source_team_id, probe)
        key = await audit.current_context_key(db, "team", source_team_id)
        if key is None:
            raise SetupSupervisorError(_CHANGED)
        return SupervisorResolution(BindSupervisor(actor_id=actor_id, session_id=session_id, source_team_id=source_team_id,
            expected_binding_version=team.supervisor_binding_version, expected_team_context_key=key), ())
    except SetupSupervisorError as exc:
        return SupervisorResolution(None, (), Check("blocked", exc.code, "Review the proposing Supervisor and preview again."))


async def resolve_first_supervisor(db, *, request, owner_user_id, checkout, base_branch, base_commit,
                                    reused_records, probe=PaneProbe()):
    """Read the same deterministic actor selection as managed launch, without allocating an actor."""
    try:
        team_id = next((record.team_id for record in reversed(reused_records) if record.team_id is not None), None)
        team = await db.get(AgentTeamPreset, team_id) if team_id is not None else None
        if team_id is not None and (team is None or not await is_active_team_director(db, team_id, owner_user_id)):
            raise SetupSupervisorError(_CHANGED)
        actor = await service._select_owned_actor(db, owner_user_id, team_id)
        actor_id = actor.id if actor else None
        if team and (team.supervisor_binding_source == "factory" or team.supervisor_actor_id not in (None, actor_id)):
            raise SetupSupervisorError(_CHANGED)
        latest = await _latest(db, actor_id) if actor_id else None
        live = latest is not None and (latest.ended_at is None or latest.state == "lost")
        if live:
            await _live(latest, probe)
            if latest.owner_user_id == owner_user_id and latest.preset_id != team_id:
                raise SetupSupervisorError(_OTHER_TEAM)
        worktree = await observe_worktree(checkout.path, request.repo_owner, request.repo_name, actor_id)
        if not worktree.existing and worktree.branch_exists and worktree.branch_commit != base_commit:
            raise SetupSupervisorError(_WORKTREE)
        mode = _mode(request.harness, worktree)
        record = None
        if live:
            scope_id = next((item.scope_id for item in reversed(reused_records) if item.scope_id is not None), None)
            if (latest.preset_id != team_id or latest.scope_id != scope_id or latest.owner_user_id != owner_user_id
                    or latest.provider != request.harness or latest.permission_mode is None or not worktree.existing
                    or latest.checkout_path != worktree.path):
                raise SetupSupervisorError(_CHANGED)
            mode = _mode(request.harness, worktree, latest.permission_mode)
            await _require_setup_screen(latest, probe)
            record = latest
        key = await audit.current_context_key(db, "team", team_id) if team_id else None
        if team_id and not key:
            raise SetupSupervisorError(_CHANGED)
        supervisor = FirstSupervisor(actor_id=actor_id, expected_binding_version=team.supervisor_binding_version if team else 0,
            expected_team_context_key=key, permission_mode=mode, model=record.model if record else None,
            effort=record.effort if record else None, session_id=record.id if record else None, worktree=worktree)
        changes = () if record else (ComputerChange(kind="worktree", path=worktree.path),
            ComputerChange(kind="folder_trust", path=checkout.path if request.harness == "claude-code" else worktree.path),
            ComputerChange(kind="mail_configuration", path=str(
                get_codex_home() / "config.toml" if request.harness == "codex-cli" else get_claude_user_config_file())))
        return SupervisorResolution(supervisor, changes)
    except SetupSupervisorError as exc:
        remedy = _SETUP_REMEDIES.get(exc.code, "Review the Supervisor and preview again.")
        return SupervisorResolution(None, (), Check("blocked", exc.code, remedy))
    except (OSError, ValueError, RuntimeError):
        return SupervisorResolution(None, (), Check("unknown", _WORKTREE, "Check the Supervisor checkout."))


async def _target(db, principal: Principal, plan: SetupPlan, step: SetupAuditRecord, *, reserved_actor_id=None):
    """Recheck the proven team and scope under the policy lock, before any setup effect."""
    if setup_layout_check().status != "ready":
        raise SetupSupervisorError("setup_dedicated_unsupported")
    try:
        await _require_admin(db, plan, principal)
    except SetupTeamError:
        raise SetupSupervisorError("setup_owner_changed", 403) from None
    if (step.step != "scope" or step.plan_hash != plan_hash(plan) or step.owner_user_id != plan.owner_user_id
            or step.repository_id != plan.repository_id or step.team_name != plan.team_name
            or step.checkout_path != plan.checkout.path or step.team_id is None or step.scope_id is None):
        raise SetupSupervisorError(_CHANGED)
    team = await db.get(AgentTeamPreset, step.team_id, populate_existing=True)
    scope = await db.get(TeamGithubScope, step.scope_id, populate_existing=True)
    if (team is None or scope is None or scope.preset_id != team.id or team.name != plan.team_name
            or team.created_by_user_id != principal.user_id
            or team.autonomy_enabled or team.leader_slot_id != step.leader_slot_id
            or step.team_context_key != await audit.current_context_key(db, "team", team.id)
            or step.scope_context_key != await audit.current_context_key(db, "scope", scope.id)
            or not await is_active_team_director(db, team.id, principal.user_id)):
        raise SetupSupervisorError(_CHANGED)
    try:
        _check_scope(plan, scope)
        leader_id = await _roster(db, plan, team)
    except SetupTeamError:
        raise SetupSupervisorError(_CHANGED) from None
    if leader_id != step.leader_slot_id or list(await db.scalars(select(TeamGithubScope.id).where(
            TeamGithubScope.preset_id == team.id))) != [scope.id]:
        raise SetupSupervisorError(_CHANGED)
    if team.supervisor_binding_source == "factory" or (await read_factory_supervisor(db))["actor_id"] is not None:
        raise SetupSupervisorError("setup_inherited_supervisor")
    if (team.supervisor_actor_id is None) != (team.supervisor_binding_source is None):
        raise SetupSupervisorError(_CHANGED)
    expected_actor = reserved_actor_id if reserved_actor_id is not None else plan.supervisor.actor_id
    if team.supervisor_actor_id is not None and team.supervisor_actor_id != expected_actor:
        raise SetupSupervisorError("team_has_other_supervisor")
    checks, actual = await check_checkout(Path(scope.repo_path), plan.repo_owner, plan.repo_name, plan.base_branch, plan.base_commit)
    if (actual is None or any(check.status != "ready" for check in checks.values())
            or (not plan.checkout.clone and actual != plan.checkout.existing)):
        raise SetupSupervisorError(_WORKTREE)
    return team, scope


async def _first_selection(db, plan, step, team, scope, probe):
    first = plan.supervisor
    if not isinstance(first, FirstSupervisor) or (first.expected_team_context_key is not None
            and first.expected_team_context_key != step.team_context_key) or team.supervisor_binding_version != first.expected_binding_version:
        raise SetupSupervisorError(_CHANGED)
    if first.permission_mode != _mode(plan.harness, first.worktree, first.permission_mode if first.session_id is not None else None):
        raise SetupSupervisorError("setup_supervisor_mode_changed")
    actor = await service._select_owned_actor(db, plan.owner_user_id, team.id)
    if (actor.id if actor else None) != first.actor_id:
        raise SetupSupervisorError(_CHANGED)
    record = await _latest(db, actor.id) if actor else None
    if record and (record.ended_at is None or record.state == "lost"):
        await _live(record, probe)
        if (record.id != first.session_id or record.owner_user_id != plan.owner_user_id or record.preset_id != team.id
                or record.scope_id != scope.id or team.supervisor_actor_id != actor.id or team.supervisor_binding_source != "team"
                or (record.provider, record.permission_mode, record.model, record.effort, record.checkout_path) != (
                    plan.harness, first.permission_mode, first.model, first.effort, first.worktree.path)):
            raise SetupSupervisorError(_CHANGED)
        await check_worktree(scope, actor.id, first.worktree, plan.base_commit)
        await _require_setup_screen(record, probe)
        return actor, record
    if first.session_id is not None:
        raise SetupSupervisorError(_CHANGED)
    return actor, None


async def check_reservation(db, principal, request, expectations: SetupExpectation, probe):
    plan, step = expectations
    team, scope = await _target(db, principal, plan, step)
    actor, record = await _first_selection(db, plan, step, team, scope, probe)
    first = plan.supervisor
    if record is not None or (request.preset_id, request.scope_id, request.provider, request.permission_mode, request.model,
            request.effort) != (team.id, scope.id, plan.harness, first.permission_mode, first.model, first.effort):
        raise SetupSupervisorError(_CHANGED)
    if actor is None:
        actor = await service.external_agent_mail_service.stage_owned_actor(db, owner_user_id=principal.user_id)
    await check_worktree(scope, actor.id, materialize_worktree(first, actor.id), plan.base_commit)
    return actor


async def check_launch_after_reserve(db, principal, expectations: SetupExpectation, record, version, reserved_actor_id):
    plan, step = expectations
    team, scope = await _target(db, principal, plan, step, reserved_actor_id=reserved_actor_id)
    first = plan.supervisor
    actor = await db.get(MailExternalActor, reserved_actor_id, populate_existing=True)
    if (record.actor_id != reserved_actor_id or not _actor_owned(actor, principal.user_id)
            or team.supervisor_actor_id != record.actor_id or team.supervisor_binding_source != "team"
            or team.supervisor_binding_version != (version if version is not None else first.expected_binding_version)
            or record.provider != plan.harness or record.permission_mode != first.permission_mode
            or first.permission_mode != _mode(plan.harness, first.worktree, first.permission_mode)):
        raise SetupSupervisorError(_CHANGED)
    await check_worktree(scope, record.actor_id, materialize_worktree(first, record.actor_id), plan.base_commit, prepared=True)


async def record_supervisor_success(db, principal, expectations: SetupExpectation, actor_id: int) -> None:
    plan, step = expectations
    try:
        await record_setup_event(db, plan, step.setup_id, "supervisor", principal, team_id=step.team_id,
            leader_slot_id=step.leader_slot_id, scope_id=step.scope_id, actor_id=actor_id)
    except Exception:
        raise SetupSupervisorError("setup_supervisor_provenance_failed") from None


async def start_first_supervisor(db: AsyncSession, plan: SetupPlan, principal: Principal, scope_step: SetupAuditRecord,
                                 *, spawner=service.spawn, probe=PaneProbe()) -> SupervisorSession:
    first = plan.supervisor
    if not isinstance(first, FirstSupervisor):
        raise SetupSupervisorError(_CHANGED)
    if first.session_id is not None:
        try:
            await serialize_policy_write(db)
            team, scope = await _target(db, principal, plan, scope_step)
            _, record = await _first_selection(db, plan, scope_step, team, scope, probe)
            await record_supervisor_success(db, principal, (plan, scope_step), record.actor_id)
            await db.commit()
            return record
        except Exception:
            await db.rollback()
            raise
    request = service.SupervisorLaunch(preset_id=scope_step.team_id, scope_id=scope_step.scope_id, provider=plan.harness,
                                       model=first.model, effort=first.effort, permission_mode=first.permission_mode)
    return await service.launch(db, principal, request, spawner=spawner, probe=probe, setup_expectations=(plan, scope_step))


async def bind_proposing_supervisor(db: AsyncSession, plan: SetupPlan, principal: Principal, scope_step: SetupAuditRecord,
                                    *, probe=PaneProbe()) -> SupervisorSession:
    expected = plan.supervisor
    if not isinstance(expected, BindSupervisor):
        raise SetupSupervisorError(_CHANGED)
    try:
        await serialize_policy_write(db)
        team, _ = await _target(db, principal, plan, scope_step)
        source, record = await _source(db, principal.user_id, expected.actor_id, expected.session_id, expected.source_team_id, probe)
        if (source.supervisor_binding_version != expected.expected_binding_version
                or await audit.current_context_key(db, "team", source.id) != expected.expected_team_context_key):
            raise SetupSupervisorError(_CHANGED)
        if team.supervisor_actor_id != expected.actor_id:
            await binding.apply_binding(db, team.id, actor_id=expected.actor_id, grace_seconds=None, set_grace=False,
                recording_actor=audit.derive_actor(actor_kind="operator", via=principal.via),
                reason="factory_setup_bind", expected_binding_version=team.supervisor_binding_version,
                expected_team_context_key=scope_step.team_context_key)
        elif team.supervisor_binding_source != "team":
            raise SetupSupervisorError(_CHANGED)
        await record_supervisor_success(db, principal, (plan, scope_step), record.actor_id)
        await db.commit()
        return record
    except Exception:
        await db.rollback()
        raise
