"""Read-only setup observations. The legacy route shares the GitHub reads."""

import asyncio
import os
import pwd
import stat
import subprocess
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Literal, Protocol, TypeVar

import httpx
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import listed_permission_modes, settings
from app.models.database import AgentTeamPreset, AgentTeamSlot, TeamGithubScope
from app.models.schemas import SetupPreflightCheck
from app.services.agent_mail_install_service import synth_city_base_url
from app.services.factory_audit_service import current_context_key
from app.services.factory_supervisor import read_factory_supervisor
from app.services.github_client import GithubClient, GithubClientResponseError, github_client
from app.services.installation.checks import harnesses
from app.services.installation.engine import CheckContext
from app.services.installation.layout import LayoutResult, load_layout
from app.services.supervisor_sessions.tmux import supervisor_tmux_command, supervisor_tmux_problem
from app.services.team_workspace_trust import _primary_checkout, _read_restricted, _snapshot, native_user
from .plan import build_plan
from .contracts import (
    BranchName, CheckoutPlan, Commit, ComputerChange, DirectoryIdentity, ExistingCheckout,
    FirstSupervisor, LabelPlan, Origin, OwnerName, PositiveId, PreflightFacts, ProvenanceLookup,
    RepoName, SetupAuditRecord, SetupRequest, SupervisorPlan,
)


T = TypeVar("T")


def github_rate_limited(exc: httpx.HTTPStatusError) -> bool:
    """Recognize GitHub rate limits without treating every 403 as one."""
    response = exc.response
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    if response.headers.get("x-ratelimit-remaining") == "0" or response.headers.get("retry-after"):
        return True
    try:
        body = response.json()
    except ValueError:
        return False
    message = body.get("message", "") if isinstance(body, dict) else ""
    message = message.casefold() if isinstance(message, str) else ""
    return "rate limit" in message or "secondary rate" in message


async def observe_github(
    operation: Awaitable[T], *, prefix: str, ready: str, denied: str,
    incomplete: str | None = None, missing: str | None = None,
) -> tuple[SetupPreflightCheck, T | None]:
    """Keep the old route's codes, including incomplete pagination and rate limits."""
    try:
        value = await asyncio.wait_for(operation, timeout=5.0)
    except asyncio.TimeoutError:
        return SetupPreflightCheck(status="unknown", code=f"{prefix}_timeout"), None
    except httpx.HTTPStatusError as exc:
        if github_rate_limited(exc):
            return SetupPreflightCheck(status="unknown", code="github_rate_limited"), None
        if exc.response.status_code in (403, 404):
            return SetupPreflightCheck(status="blocked", code=denied), None
        return SetupPreflightCheck(status="unknown", code=f"{prefix}_failed"), None
    except GithubClientResponseError:
        return SetupPreflightCheck(status="unknown", code=incomplete or f"{prefix}_failed"), None
    except Exception:
        return SetupPreflightCheck(status="unknown", code=f"{prefix}_failed"), None
    if missing and value is None:
        return SetupPreflightCheck(status="blocked", code=missing), None
    return SetupPreflightCheck(status="ready", code=ready), value


Status = Literal["ready", "repairable", "blocked", "unknown"]
SETUP_UNSUPPORTED = "setup_dedicated_unsupported"
PROVENANCE_CONFLICT_REMEDY = "Select a new team name."
DEFERRED_CHECKS = ("checkout_identity", "fetch_origin", "push_origin", "local_base")


@dataclass(frozen=True)
class Check:
    status: Status
    code: str
    remedy: str = "No action required."


@dataclass(frozen=True)
class SupervisorResolution:
    supervisor: SupervisorPlan | None
    computer_changes: tuple[ComputerChange, ...]
    check: Check = Check("ready", "supervisor_resolved")


class SupervisorResolver(Protocol):
    async def __call__(
        self, *, request: SetupRequest, owner_user_id: int, checkout: CheckoutPlan,
        base_branch: str, base_commit: str, reused_records: tuple[SetupAuditRecord, ...],
    ) -> SupervisorResolution: ...


@dataclass(frozen=True)
class PreflightResult:
    checks: dict[str, Check]
    deferred: tuple[str, ...] = ()
    facts: PreflightFacts | None = None

    @property
    def status(self) -> Status:
        states = {check.status for check in self.checks.values()}
        if "blocked" in states:
            return "blocked"
        if "unknown" in states or self.facts is None:
            return "unknown"
        return "repairable" if "repairable" in states else "ready"


def setup_layout_check(layout: LayoutResult | None = None) -> Check:
    try:
        found = layout or load_layout()
    except (OSError, ValueError, KeyError):
        return Check("blocked", SETUP_UNSUPPORTED, "Use Add a repository in the factory instead.")
    if found.errors or found.layout.mode != "quick_start":
        return Check("blocked", SETUP_UNSUPPORTED, "Use Add a repository in the factory instead.")
    return Check("ready", "setup_quick_start")


def factory_home() -> Path:
    return Path(pwd.getpwuid(os.geteuid()).pw_dir).resolve()


def setup_environment() -> dict[str, str]:
    """Git and gh use the factory's own home and no inherited credential or configuration override."""
    return {"HOME": str(factory_home()), "PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C",
            "GH_HOST": "github.com", "GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}


def _command(*argv: str) -> str | None:
    result = subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL,
                            cwd="/", env=setup_environment(), timeout=5, check=False)
    return result.stdout.decode("utf-8").removesuffix("\n") if result.returncode == 0 else None


async def stored_github_ready(owner: str, repo: str, repository_id: int) -> bool:
    if settings.test_instance:
        return False
    result = await asyncio.to_thread(_command, "gh", "api", "--hostname", "github.com",
                                     f"repos/{owner}/{repo}", "--jq", ".id")
    return result == str(repository_id)


def _directory_identity(path: Path) -> DirectoryIdentity:
    stat = path.stat()
    return DirectoryIdentity(device=stat.st_dev, inode=stat.st_ino)


def _matching_origin(raw: str | None, owner: str, repo: str) -> bool:
    try:
        remote = TypeAdapter(Origin).validate_python(raw)
    except ValidationError:
        return False
    name = remote.casefold().split("github.com", 1)[1].lstrip("/:").removesuffix(".git")
    return name == f"{owner}/{repo}".casefold()


async def check_checkout(
    path: Path, owner: str, repo: str, branch: str, commit: str,
) -> tuple[dict[str, Check], ExistingCheckout | None]:
    """Check a primary checkout, also on the private clone before S3 publishes it."""
    def git(*args: str) -> str | None:
        return _command("git", "-C", str(path), *args)

    def inspect() -> tuple[dict[str, Check], ExistingCheckout | None]:
        top = git("rev-parse", "--show-toplevel")
        git_dir = git("rev-parse", "--absolute-git-dir")
        common = git("rev-parse", "--path-format=absolute", "--git-common-dir")
        if not (top and git_dir and common and Path(top).resolve() == path.resolve()
                and Path(git_dir).resolve() == Path(common).resolve()):
            return {"checkout_identity": Check("blocked", "checkout_identity_mismatch", "Select a primary checkout.")}, None
        fetch = git("remote", "get-url", "--all", "origin")
        push = git("remote", "get-url", "--push", "--all", "origin")
        local = git("rev-parse", "--verify", f"refs/remotes/origin/{branch}^{{commit}}")
        checks = {
            "checkout_identity": Check("ready", "checkout_identity_matches"),
            "fetch_origin": (Check("ready", "fetch_origin_matches") if _matching_origin(fetch, owner, repo)
                             else Check("blocked", "fetch_origin_mismatch", "Check git remote get-url origin.")),
            "push_origin": (Check("ready", "push_origin_matches") if _matching_origin(push, owner, repo)
                            else Check("blocked", "push_origin_mismatch", "Check git remote get-url --push origin.")),
            "local_base": (Check("ready", "local_base_matches") if local == commit
                           else Check("blocked", "local_base_mismatch", "Run git fetch origin and preview again.")),
        }
        if any(check.status != "ready" for check in checks.values()) or fetch is None or push is None:
            return checks, None
        return checks, ExistingCheckout(fetch_origin=fetch, push_origin=push, folder=_directory_identity(path),
                                        git_folder=_directory_identity(Path(git_dir)))

    try:
        return await asyncio.to_thread(inspect)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"checkout_identity": Check("unknown", "checkout_check_failed", "Check git status in the checkout.")}, None


def _checkout_location(request: SetupRequest, owner: str, repo: str, repair: bool) -> tuple[Path, Check]:
    home = factory_home()
    root = Path(settings.setup_checkout_root).expanduser().resolve()
    given = request.repo_path is not None
    raw = Path(request.repo_path).expanduser() if request.repo_path is not None else root / owner / repo / "main"
    path = raw.resolve()
    if not path.is_relative_to(home) or (not given and (not path.is_relative_to(root) or raw.is_symlink())):
        return path, Check("blocked", "checkout_path_outside_home", "Select a checkout in the factory account's home.")
    if path.is_dir():
        return path, Check("ready", "checkout_available")
    if raw.exists() or raw.is_symlink() or given or not repair:
        return path, Check("blocked", "checkout_unavailable", "Select an available primary checkout.")
    for parent in path.parents:
        try:
            info = parent.stat()
        except FileNotFoundError:
            continue
        except NotADirectoryError:
            break
        if stat.S_ISDIR(info.st_mode) and os.access(parent, os.W_OK | os.X_OK, effective_ids=True):
            return path, Check("repairable", "checkout_clone_required", "Setup will clone this checkout after approval.")
        break
    return path, Check("blocked", "checkout_parent_unavailable", "Check the parent folders and SETUP_CHECKOUT_ROOT permissions.")


def _label(labels: list[str], name: str, repair: bool) -> tuple[Check, LabelPlan]:
    matches = [label for label in labels if label.casefold() == name.casefold()]
    if len(matches) == 1:
        return Check("ready", "selected_label_exists"), LabelPlan(name=matches[0], create=False)
    if matches:
        return Check("unknown", "label_check_incomplete", "Check gh label list and preview again."), LabelPlan(name=name, create=False)
    if repair:
        return Check("repairable", "selected_label_missing", "Setup will create this label after approval."), LabelPlan(name=name, create=True)
    return Check("blocked", "selected_label_missing", "Create the label with gh label create."), LabelPlan(name=name, create=False)


def codex_folder_trusted(path: str) -> bool:
    """Only a readable trust entry for the primary checkout proves Codex trust."""
    try:
        primary = _primary_checkout(Path(path).resolve(strict=True))
        user = native_user(supervisor_tmux_command())
        config_path = Path(user.environment.get("CODEX_HOME") or user.home / ".codex") / "config.toml"
        if user.uid != os.geteuid() or not config_path.is_absolute():
            return False
        before = _snapshot(config_path)
        if before is None or before[3] != user.uid:
            return False
        config = tomllib.loads(_read_restricted(config_path, before))
        return config["projects"][str(primary)]["trust_level"] == "trusted"
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return False


# From least to most permission. Configuration order selects the factory default.
_PERMISSION_RANK = {"ask": 0, "unattended": 1, "full_access": 2}


def approved_permission_mode(provider: str, trusted: bool, live_mode: str | None = None) -> str | None:
    modes = listed_permission_modes(settings.supervisor_permission_modes)
    ceiling = "ask" if provider == "codex-cli" and not trusted else modes[0]
    if ceiling not in modes or ceiling not in _PERMISSION_RANK:
        return None
    if live_mode is None:
        return ceiling
    if live_mode in modes and live_mode in _PERMISSION_RANK and _PERMISSION_RANK[live_mode] <= _PERMISSION_RANK[ceiling]:
        return live_mode
    return None


async def harness_checks(request: SetupRequest, layout: LayoutResult) -> dict[str, Check]:
    ctx = CheckContext(layout, settings, datetime.now(timezone.utc), None, True)
    results = await harnesses.selected_harness_readings(ctx, request.harness)
    command = "claude" if request.harness == "claude-code" else "codex"
    remedies = {"binary": f"Install {command} and run {command} --version.",
                "login": f"Sign in with {command}.", "agent_mail": f"Run synth-city agent-mail apply {request.harness} --url {synth_city_base_url()}",
                "codex_login_expiry": "Run codex login."}
    return {f"harness.{name}": Check("ready" if reading.state in {"pass", "warn"} else
                                     "blocked" if reading.state == "fail" else "unknown",
                                     f"harness_{name}_{reading.state}",
                                     "No action required." if reading.state in {"pass", "warn"} else remedies[name])
            for name, reading in results.items()}


def _remote_check(check: SetupPreflightCheck, remedy: str) -> Check:
    return Check(check.status, check.code, remedy if check.status != "ready" else "No action required.")


async def inspect_setup(
    db: AsyncSession, request: SetupRequest, *, owner_user_id: int, provenance_lookup: ProvenanceLookup,
    supervisor_resolver: SupervisorResolver, client: GithubClient = github_client,
) -> PreflightResult:
    try:
        layout = load_layout()
    except (OSError, ValueError, KeyError):
        return PreflightResult({"layout": Check("blocked", SETUP_UNSUPPORTED, "Use Add a repository in the factory instead.")})
    checks = {"layout": setup_layout_check(layout)}
    if checks["layout"].status == "blocked":
        return PreflightResult(checks)
    if db.get_bind().dialect.name != "sqlite":
        checks["database"] = Check("blocked", "setup_sqlite_required", "Configure DATABASE_URL for SQLite.")
        return PreflightResult(checks)
    checks["database"] = Check("ready", "setup_sqlite")
    if settings.test_instance:
        try:
            _, checks["checkout"] = _checkout_location(request, request.repo_owner, request.repo_name, False)
        except (OSError, RuntimeError, ValueError, KeyError):
            checks["checkout"] = Check("unknown", "checkout_path_unknown", "Check SETUP_CHECKOUT_ROOT.")
        checks["repository"] = Check("unknown", "setup_offline", "Run setup on the online factory.")
        checks["dispatch_label"] = checks["design_label"] = checks["repository"]
        return PreflightResult(checks)
    if not settings.github_token:
        checks["repository"] = Check("blocked", "polling_credential_missing", "Configure the GitHub polling credential.")
        return PreflightResult(checks)
    observed, info = await observe_github(client.get_repository(request.repo_owner, request.repo_name),
                                         prefix="repository_check", ready="repository_readable", denied="repository_not_readable")
    checks["repository"] = _remote_check(observed, "Run gh auth login and check repository access.")
    if info is None:
        if observed.status == "ready":
            checks["repository"] = Check("unknown", "repository_identity_unknown", "Check gh repo view.")
        return PreflightResult(checks)
    try:
        owner, repo = info["full_name"].split("/")
        owner = TypeAdapter(OwnerName).validate_python(owner)
        repo = TypeAdapter(RepoName).validate_python(repo)
        repository_id = TypeAdapter(PositiveId).validate_python(info["id"], strict=True)
        branch = TypeAdapter(BranchName).validate_python(info["default_branch"] if request.base_ref == "origin/HEAD"
                                                          else request.base_ref.removeprefix("origin/"))
    except (KeyError, ValueError, AttributeError, TypeError):
        checks["repository"] = Check("unknown", "repository_identity_unknown", "Check gh repo view and preview again.")
        return PreflightResult(checks)
    ref_status, ref = await observe_github(client.get_ref(owner, repo, branch, token=settings.github_token),
                                           prefix="base_branch_check", ready="base_branch_exists",
                                           denied="base_branch_not_readable", missing="base_branch_missing")
    checks["base_branch"] = _remote_check(ref_status, "Check git ls-remote origin and preview again.")
    try:
        if ref is None or ref["ref"] != f"refs/heads/{branch}" or ref["object"]["type"] != "commit":
            raise ValueError
        commit = TypeAdapter(Commit).validate_python(ref["object"]["sha"])
    except (KeyError, ValueError, TypeError):
        if checks["base_branch"].status == "ready":
            checks["base_branch"] = Check("unknown", "base_commit_unknown", "Check git ls-remote origin.")
        return PreflightResult(checks)
    label_status, labels = await observe_github(client.list_repo_labels(owner, repo), prefix="label_check",
                                                ready="selected_labels_exist", denied="labels_not_readable",
                                                incomplete="label_check_incomplete")
    if not isinstance(labels, list) or not all(isinstance(label, str) for label in labels):
        check = (_remote_check(label_status, "Check gh label list.") if label_status.status != "ready" else
                 Check("unknown", "label_check_incomplete", "Check gh label list."))
        checks["dispatch_label"] = checks["design_label"] = check
        return PreflightResult(checks)
    checks["dispatch_label"], dispatch_label = _label(labels, "albiex-synth-city-ready", True)
    checks["design_label"], design_label = _label(labels, "albiex-synth-city-design", True)
    try:
        path, checks["checkout"] = _checkout_location(request, owner, repo, True)
    except (OSError, RuntimeError, ValueError, KeyError):
        checks["checkout"] = Check("unknown", "checkout_path_unknown", "Check SETUP_CHECKOUT_ROOT and the checkout path.")
        return PreflightResult(checks)
    deferred = DEFERRED_CHECKS if checks["checkout"].status == "repairable" else ()
    existing = None
    if checks["checkout"].status == "ready":
        checkout_checks, existing = await check_checkout(path, owner, repo, branch, commit)
        checks.update(checkout_checks)
    if any(check.status in {"blocked", "unknown"} for check in checks.values()):
        return PreflightResult(checks, deferred)
    try:
        checkout = CheckoutPlan(path=str(path), clone=bool(deferred), existing=existing)
    except ValidationError:
        checks["checkout"] = Check("unknown", "checkout_path_unknown", "Check SETUP_CHECKOUT_ROOT and the checkout path.")
        return PreflightResult(checks, deferred)
    try:
        signed_in = await stored_github_ready(owner, repo, repository_id)
        checks["github_signin"] = (Check("ready", "github_signin_ready") if signed_in else
                                   Check("blocked", "github_signin_required", "Run gh auth login and check repository access."))
    except (OSError, ValueError, subprocess.SubprocessError):
        checks["github_signin"] = Check("unknown", "github_signin_unknown", "Run gh auth status --hostname github.com.")
    probe, _ = await observe_github(client.probe_check_runs(owner, repo, branch, token=settings.github_token),
                                    prefix="checks_read", ready="checks_readable", denied="checks_not_readable")
    checks["checks_read"] = _remote_check(probe, "Check the GitHub polling credential's access to check runs.")
    try:
        checks.update(await harness_checks(request, layout))
    except Exception:
        checks["harness"] = Check("unknown", "harness_check_failed", "Check the selected harness and its Agent Mail installation.")
    tmux_problem = await asyncio.to_thread(supervisor_tmux_problem)
    checks["tmux"] = Check("blocked", "setup_tmux_unavailable", "Run tmux -V and check the installation.") if tmux_problem else Check("ready", "setup_tmux_ready")
    if any(check.status in {"blocked", "unknown"} for check in checks.values()):
        return PreflightResult(checks, deferred)
    # The team module imports the API that uses these preflight checks.
    from .team import SetupTeamError

    with db.no_autoflush:
        team_name = request.team_name or repo
        try:
            try:
                records = await provenance_lookup(owner_user_id=owner_user_id, repository_id=repository_id,
                                                  team_name=team_name, checkout_path=str(path))
            except SetupTeamError as exc:
                if exc.code != "setup_provenance_conflict":
                    raise
                checks["provenance"] = Check("blocked", exc.code, PROVENANCE_CONFLICT_REMEDY)
                return PreflightResult(checks, deferred)
            team = await db.scalar(select(AgentTeamPreset).where(AgentTeamPreset.name == team_name))
            factory_binding = await read_factory_supervisor(db)
            if factory_binding["actor_id"] is not None or (team and team.supervisor_binding_source == "factory"):
                checks["provenance"] = Check("blocked", "setup_factory_supervisor_present", "Remove the inherited Supervisor binding before setup.")
                return PreflightResult(checks, deferred)
            if any((record.owner_user_id, record.repository_id, record.team_name, record.checkout_path) !=
                   (owner_user_id, repository_id, team_name, str(path)) for record in records):
                checks["provenance"] = Check("blocked", "setup_provenance_conflict", "Review the recorded setup target.")
                return PreflightResult(checks, deferred)
            team_ids = {record.team_id for record in records if record.team_id is not None}
            if (team is None and team_ids) or (team and (team.autonomy_enabled or team_ids != {team.id})):
                checks["provenance"] = Check("blocked", "setup_team_conflict", "Select a new team name or review the recorded setup.")
                return PreflightResult(checks, deferred)
            scopes: list[TeamGithubScope] = []
            if team:
                team_key = await current_context_key(db, "team", team.id)
                if not team_key or any(record.team_context_key != team_key for record in records if record.team_id is not None):
                    checks["provenance"] = Check("blocked", "setup_team_conflict", "Review the team lifetime in setup history.")
                    return PreflightResult(checks, deferred)
                scopes = list((await db.scalars(select(TeamGithubScope).where(TeamGithubScope.preset_id == team.id))).all())
                if {scope.id for scope in scopes} != {record.scope_id for record in records if record.scope_id is not None} or any(scope.enabled for scope in scopes):
                    checks["provenance"] = Check("blocked", "setup_scope_conflict", "Review the existing scope before setup.")
                    return PreflightResult(checks, deferred)
                for scope in scopes:
                    key = await current_context_key(db, "scope", scope.id)
                    if not key or any(record.scope_context_key != key for record in records if record.scope_id == scope.id):
                        checks["provenance"] = Check("blocked", "setup_scope_conflict", "Review the scope lifetime in setup history.")
                        return PreflightResult(checks, deferred)
            resolution = await supervisor_resolver(request=request, owner_user_id=owner_user_id, checkout=checkout,
                                                   base_branch=branch, base_commit=commit, reused_records=records)
        except Exception:
            checks["provenance"] = Check("unknown", "setup_provenance_unknown", "Review setup history and preview again.")
            return PreflightResult(checks, deferred)
        if not isinstance(resolution, SupervisorResolution):
            checks["supervisor"] = Check("unknown", "setup_supervisor_unknown", "Review the Supervisor and preview again.")
            return PreflightResult(checks, deferred)
        checks["provenance"] = Check("ready", "setup_provenance_resolved")
        checks["supervisor"] = resolution.check
        if resolution.check.status == "repairable":
            checks["supervisor"] = Check("blocked", "setup_supervisor_unready", "Review the Supervisor and preview again.")
        supervisor = resolution.supervisor
        if supervisor is None or resolution.check.status != "ready":
            if supervisor is None and resolution.check.status == "ready":
                checks["supervisor"] = Check("unknown", "setup_supervisor_unknown", "Review the Supervisor and preview again.")
            return PreflightResult(checks, deferred)
        if team and team.supervisor_actor_id is not None and team.supervisor_actor_id != supervisor.actor_id:
            checks["supervisor"] = Check("blocked", "setup_other_supervisor", "Review the existing team Supervisor.")
            return PreflightResult(checks, deferred)
        if isinstance(supervisor, FirstSupervisor):
            trusted = request.harness != "codex-cli" or (not checkout.clone and await asyncio.to_thread(
                codex_folder_trusted, checkout.path))
            mode = approved_permission_mode(request.harness, trusted,
                supervisor.permission_mode if supervisor.session_id is not None else None)
            if mode is None:
                code = "setup_codex_trust_required" if not trusted and "ask" not in listed_permission_modes(
                    settings.supervisor_permission_modes) else "setup_supervisor_mode_changed"
                checks["folder_trust"] = Check("blocked", code, "Review the Supervisor mode and folder trust.")
                return PreflightResult(checks, deferred)
            checks["folder_trust"] = Check("ready", "setup_permission_mode_resolved")
            supervisor = supervisor.model_copy(update={"permission_mode": mode})
        try:
            facts = PreflightFacts(owner_user_id=owner_user_id, repo_owner=owner, repo_name=repo,
                                  repository_id=repository_id, checkout=checkout, base_branch=branch, base_commit=commit,
                                  dispatch_label=dispatch_label, design_label=design_label, supervisor=supervisor,
                                  reused_records=records, computer_changes=resolution.computer_changes)
        except ValidationError:
            checks["facts"] = Check("unknown", "setup_facts_unknown", "Review the setup inputs and preview again.")
            return PreflightResult(checks, deferred)
        if team:
            plan = build_plan(request, facts)
            try:
                slots = (await db.scalars(select(AgentTeamSlot).where(AgentTeamSlot.preset_id == team.id)
                                          .order_by(AgentTeamSlot.position, AgentTeamSlot.id))).all()
            except Exception:
                checks["provenance"] = Check("unknown", "setup_provenance_unknown", "Review setup history and preview again.")
                return PreflightResult(checks, deferred)
            roster = [(slot.display_name, slot.role, slot.provider, slot.repo_path) for slot in slots]
            expected = [(slot.display_name, slot.role, plan.harness, plan.checkout.path) for slot in plan.roster]
            leader_ids = {record.leader_slot_id for record in records if record.leader_slot_id is not None}
            if (roster != expected or leader_ids != ({team.leader_slot_id} if team.leader_slot_id else set())
                    or any(not slot.enabled or slot.charter or slot.area_labels or slot.launch_options
                           or slot.launch_mode != "plain" or slot.bootstrap_prompt for slot in slots)):
                checks["provenance"] = Check("blocked", "setup_team_conflict", "Review the existing roster and Leader.")
                return PreflightResult(checks, deferred)
            scope_settings = plan.scope.model_dump()
            scope_settings.update(repo_owner=owner, repo_name=repo, repo_path=str(path), base_ref=f"origin/{branch}")
            if any(any(getattr(scope, field) != value for field, value in scope_settings.items()) for scope in scopes):
                checks["provenance"] = Check("blocked", "setup_scope_conflict", "Review the existing scope settings.")
                return PreflightResult(checks, deferred)
        return PreflightResult(checks, deferred, facts)
