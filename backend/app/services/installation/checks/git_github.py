"""Git and GitHub checks: safe.directory for each workspace, GitHub access, the base branch and CI on it."""
from __future__ import annotations

import asyncio
import json
import os
import pwd
import re
import shlex
import subprocess
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path

import httpx
import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import AgentTeamPreset, AgentTeamSlot, GithubWorkspace, SupervisorSession, TeamGithubScope
from app.services.github_client import GithubClient, GithubClientResponseError
from app.services.github_rate_limit_service import GithubRateLimited
from app.services.installation.engine import CheckContext, Fix

from . import DATABASE_UNAVAILABLE, RECOMMENDED, MachineCheck, Reading, effective_agent_user, read_command, \
    read_database

GITHUB_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class Scope:
    scope: TeamGithubScope
    preset: AgentTeamPreset
    slots: tuple[AgentTeamSlot, ...]
    workspaces: tuple[str, ...]

    @property
    def subject(self) -> str:
        return f"scope:{self.scope.id}"

    @property
    def repository(self) -> str:
        return f"{self.scope.repo_owner}/{self.scope.repo_name}"


async def _load_scopes(session: AsyncSession) -> list[Scope]:
    scopes = (await session.scalars(
        select(TeamGithubScope).where(TeamGithubScope.enabled.is_(True)).order_by(TeamGithubScope.id),
    )).all()
    loaded = []
    for scope in scopes:
        preset = await session.get(AgentTeamPreset, scope.preset_id)
        slots = tuple((await session.scalars(select(AgentTeamSlot).where(
            AgentTeamSlot.preset_id == scope.preset_id, AgentTeamSlot.enabled.is_(True),
        ).order_by(AgentTeamSlot.position))).all())
        workspaces = tuple((await session.scalars(select(GithubWorkspace.path).where(
            GithubWorkspace.scope_id == scope.id, GithubWorkspace.enabled.is_(True),
        ).order_by(GithubWorkspace.id))).all())
        loaded.append(Scope(scope, preset, slots, workspaces))
    return loaded


async def per_scope(ctx: CheckContext, judge: Callable[[Scope], Awaitable[Reading]]) -> list[Reading]:
    scopes = await read_database(ctx, _load_scopes)
    if scopes is None:
        return [Reading("unknown", DATABASE_UNAVAILABLE)]

    async def isolated(item: Scope) -> Reading:
        # One scope's failure is that scope's unknown; it never replaces its siblings' results.
        try:
            return await judge(item)
        except Exception as exc:
            return Reading("unknown", "This scope could not be checked", {"error": type(exc).__name__},
                           subject=item.subject)
    return list(await asyncio.gather(*(isolated(scope) for scope in scopes)))


def github_client(token: str | None) -> GithubClient:
    """The client for one scope's reads. Tests replace it with a MockTransport-backed client."""
    return GithubClient(token=token)


async def _scope_token(scope: TeamGithubScope, ctx: CheckContext) -> str | None:
    if scope.github_auth_mode == "app":
        from app.services.github_approval_service import GithubApprovalService
        return await GithubApprovalService.github_read_token(scope)
    return ctx.settings.github_token


async def github_read(ctx: CheckContext, item: Scope,
                      read: Callable[[GithubClient, str | None], Awaitable[object]], *,
                      retry_fix: Fix | None = None,
                      operation: str | None = None,
                      ) -> tuple[object | None, Reading | None]:
    """One bounded GitHub read for a scope: its value, or the reading that explains why there is none."""
    async def credential() -> tuple[str | None, Reading | None]:
        try:
            async with asyncio.timeout(GITHUB_TIMEOUT_SECONDS):
                return await _scope_token(item.scope, ctx), None
        except Exception as exc:
            return None, Reading("unknown", "The scope's GitHub credential is not available",
                                 {"error": type(exc).__name__}, subject=item.subject)

    token, problem = await ctx.read_once(item.scope.id, "github.credential", credential)
    if problem is not None:
        return None, problem

    async def observe() -> tuple[object | None, Reading | None, bool]:
        try:
            async with asyncio.timeout(GITHUB_TIMEOUT_SECONDS):
                return await read(github_client(token), token), None, False
        except GithubRateLimited:
            return None, Reading("unknown", "GitHub could not be read", {"reason": "rate_limited"},
                                 subject=item.subject), True
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in (403, 404):
                return None, Reading("fail", "GitHub refused the read for this repository",
                                     {"repository": item.repository, "status": str(status)},
                                     Fix(kind="info", text="Give the configured GitHub credential read access to "
                                                           f"{item.repository}."), item.subject), False
            return None, Reading("unknown", "GitHub could not be read", {"reason": f"http_{status}"},
                                 subject=item.subject), status in (408, 429) or 500 <= status < 600
        except (TimeoutError, httpx.HTTPError, GithubClientResponseError) as exc:
            return None, Reading("unknown", "GitHub could not be read", {"error": type(exc).__name__},
                                 subject=item.subject), isinstance(exc, (TimeoutError, httpx.TransportError))

    # A cached observation is shared, but retry guidance belongs to its caller.
    if operation is None:
        value, problem, retryable = await observe()
    else:
        value, problem, retryable = await ctx.read_once(item.scope.id, operation, observe)
    if retryable and problem is not None and retry_fix is not None:
        problem = replace(problem, fix=retry_fix)
    return value, problem


async def _repository(ctx: CheckContext, item: Scope, *, retry_fix: Fix | None = None) -> tuple[dict | None, Reading | None]:
    return await github_read(ctx, item, lambda client, token: client.get_repository(
        item.scope.repo_owner, item.scope.repo_name, token=token), retry_fix=retry_fix, operation="github.repository")


async def _base_branch_name(ctx: CheckContext, item: Scope) -> tuple[str | None, Reading | None]:
    base_ref = item.scope.base_ref
    if base_ref != "origin/HEAD":
        if not base_ref.startswith("origin/"):
            return None, Reading("fail", "The base branch is not an origin branch", {"base_ref": base_ref},
                                 subject=item.subject)
        return base_ref.removeprefix("origin/"), None
    repository, problem = await _repository(ctx, item)
    branch = repository.get("default_branch") if repository else None
    if problem is None and not (isinstance(branch, str) and branch):
        problem = Reading("unknown", "GitHub did not report a default branch", subject=item.subject)
    return (branch if problem is None else None), problem


# -- git.safe_directory ---------------------------------------------------------------------------------------

def _git_config(args: tuple[str, ...], home: Path | None) -> subprocess.CompletedProcess | None:
    environment = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C"}
    if home is not None:
        environment["HOME"] = str(home)  # '~' in an include path is that user's home
    try:
        return subprocess.run(("git", "config", *args), stdin=subprocess.DEVNULL, capture_output=True, timeout=3,
                              env=environment)
    except (OSError, subprocess.SubprocessError):
        return None


def _git_config_values(*scope: str, home: Path | None = None) -> list[str] | None:
    """Every safe.directory value of one configuration source and the files it includes, in order, empty values
    included. Git exits 1 when the key is absent; any other failure is unavailable evidence (``None``). A conditional
    include (``includeIf``) depends on the workspace being opened, so its presence is unavailable evidence too.
    """
    conditional = _git_config((*scope, "--includes", "--get-regexp", r"^includeif\."), home)
    if conditional is None or conditional.returncode != 1:
        return None
    completed = _git_config((*scope, "--includes", "--get-all", "safe.directory"), home)
    if completed is None:
        return None
    if completed.returncode == 1:
        return []
    if completed.returncode != 0:
        return None
    try:
        return completed.stdout.decode("utf-8").split("\n")[:-1]
    except UnicodeError:
        return None


def _protected_values(home: Path) -> list[str] | None:
    """The user's protected safe.directory values: system, then XDG global, then ~/.gitconfig."""
    values = _git_config_values("--system", home=home)
    for gitconfig in (home / ".config" / "git" / "config", home / ".gitconfig"):
        if values is None:
            return None
        if gitconfig.exists():
            more = (_git_config_values("--file", str(gitconfig), home=home)
                    if os.access(gitconfig, os.R_OK) else None)
            values = None if more is None else values + more
    return values


def _owner(path: str) -> int:
    return os.stat(path).st_uid


def _trusts(values: list[str], path: str) -> bool:
    trusted: list[str] = []
    for value in values:
        trusted = [] if value == "" else [*trusted, value]  # an empty value resets the earlier entries
    return any(entry in ("*", path) or (entry.endswith("/*") and path.startswith(entry[:-1])) for entry in trusted)


async def _supervisor_folders(session: AsyncSession) -> list[str]:
    """The folders of the managed Supervisors that have not ended. A launch records the folder when it succeeds."""
    return list((await session.scalars(select(SupervisorSession.checkout_path).where(
        SupervisorSession.ended_at.is_(None), SupervisorSession.checkout_path.is_not(None)))).all())


async def _safe_directory(ctx: CheckContext) -> list[Reading]:
    scopes = await read_database(ctx, _load_scopes)
    supervisors = await read_database(ctx, _supervisor_folders)
    if scopes is None or supervisors is None:
        return [Reading("unknown", DATABASE_UNAVAILABLE)]
    paths = sorted({path for item in scopes for path in (item.scope.repo_path, *item.workspaces)} | set(supervisors))
    users = [(os.getuid(), Path.home(), "")]
    if ctx.layout.layout.mode == "dedicated":
        agent = effective_agent_user(ctx)
        try:
            entry = await asyncio.to_thread(pwd.getpwnam, agent)
        except KeyError:
            return [Reading("unknown", "The agent user does not exist", {"agent_user": agent})]
        users.append((entry.pw_uid, Path(entry.pw_dir), f"sudo -u {shlex.quote(agent)} -H "))
    configured = [await asyncio.to_thread(_protected_values, home) for _uid, home, _prefix in users]

    readings = []
    for path in paths:
        try:
            owner = await asyncio.to_thread(_owner, path)
        except OSError:
            readings.append(Reading("unknown", "The workspace could not be read", subject=path))
            continue
        missing, unreadable = [], False
        for (uid, _home, prefix), values in zip(users, configured, strict=True):
            if uid == owner:
                continue
            if values is None:
                unreadable = True
            elif not _trusts(values, path):
                missing.append(f"{prefix}git config --global --add safe.directory {shlex.quote(path)}")
        if unreadable:
            readings.append(Reading("unknown", "A user's git configuration could not be read", subject=path))
        elif missing:
            readings.append(Reading("fail", "Git will refuse this workspace as dubious ownership", {},
                                    Fix(kind="command", text="\n".join(missing)), path))
        else:
            readings.append(Reading("pass", "Git trusts this workspace for every user", subject=path))
    return readings


# -- github.* -------------------------------------------------------------------------------------------------

def _auth_configured(scope: TeamGithubScope, ctx: CheckContext) -> bool:
    settings = ctx.settings
    app = bool(settings.github_app_id and settings.github_app_private_key_path and settings.github_app_bot_login)
    if scope.github_auth_mode == "app":
        return app and scope.github_app_installation_id is not None
    if scope.github_auth_mode == "ambient":
        return bool(settings.github_token)
    partial = bool(settings.github_app_id or settings.github_app_private_key_path) and not app
    return not partial and (bool(settings.github_token) or app)


async def _auth(ctx: CheckContext) -> Reading:
    scopes = await read_database(ctx, _load_scopes)
    if scopes is None:
        return Reading("unknown", DATABASE_UNAVAILABLE)
    missing = [item.subject for item in scopes if not _auth_configured(item.scope, ctx)]
    if missing:
        return Reading("fail", "GitHub credentials are missing for a scope", {"scopes": ", ".join(missing)},
                       Fix(kind="info", text="Set GITHUB_TOKEN, or complete the GitHub App settings, in backend/.env."))
    return Reading("pass", "GitHub credentials are configured for every enabled scope", {"scopes": str(len(scopes))})


async def _repo_fetchable(ctx: CheckContext) -> list[Reading]:
    async def judge(item: Scope) -> Reading:
        _repository_info, problem = await _repository(ctx, item)
        return problem or Reading("pass", "GitHub can read the repository", {"repository": item.repository},
                                  subject=item.subject)
    return await per_scope(ctx, judge)


async def _base_branch(ctx: CheckContext) -> list[Reading]:
    async def judge(item: Scope) -> Reading:
        branch, problem = await _base_branch_name(ctx, item)
        if problem is not None:
            return problem
        ref, problem = await github_read(ctx, item, lambda client, token: client.get_ref(
            item.scope.repo_owner, item.scope.repo_name, branch, token=token))
        if problem is not None:
            return problem
        if ref is None:
            return Reading("fail", "The base branch does not exist on GitHub", {"branch": branch},
                           Fix(kind="info", text=f"Create {branch} on GitHub, or change the scope's base branch."),
                           item.subject)
        return Reading("pass", "The base branch exists", {"branch": branch}, subject=item.subject)
    return await per_scope(ctx, judge)


_CLASS = re.compile(r"\[([A-Za-z0-9._/-]+)\]")


def _glob(pattern: str) -> re.Pattern | None:
    """GitHub's filter pattern syntax; ``None`` for a pattern this reader cannot decide.

    ``*`` stays within one path segment and ``**`` crosses segments; ``?`` and ``+`` make the preceding character
    optional or repeated; ``[...]`` is a character class; ``\\`` escapes the next character.
    """
    regex, index, atom = [], 0, False
    while index < len(pattern):
        char = pattern[index]
        if pattern.startswith("**", index):
            regex.append(".*")
            index, atom = index + 2, False
            continue
        if char == "*":
            regex.append("[^/]*")
            atom = False
        elif char in "?+":
            if not atom:
                return None
            regex.append(char)
            atom = False
        elif char == "[":
            match = _CLASS.match(pattern, index)
            if match is None:
                return None
            regex.append(f"[{match.group(1)}]")
            index, atom = match.end(), True
            continue
        elif char == "\\":
            if index + 1 >= len(pattern):
                return None
            regex.append(re.escape(pattern[index + 1]))
            index, atom = index + 2, True
            continue
        else:
            regex.append(re.escape(char))
            atom = True
        index += 1
    try:
        return re.compile("".join(regex) + "\\Z")
    except re.error:
        return None


def _matches(pattern: object, branch: str) -> bool | None:
    compiled = _glob(str(pattern))
    return None if compiled is None else compiled.match(branch) is not None


PULL_REQUEST_UPDATES = frozenset({"opened", "synchronize", "reopened"})  # GitHub's default activity types


def _patterns(value: object) -> list[str] | None:
    """A branch filter as GitHub accepts it: one non-empty pattern or a list of them; ``None`` for any other shape,
    including a list with one malformed entry, so a partly valid filter never gives a positive reading."""
    if value is None:
        return []
    patterns = [value] if isinstance(value, str) else value
    if not isinstance(patterns, list) or not all(isinstance(pattern, str) and pattern for pattern in patterns):
        return None
    return patterns


def _branch_allows(branch: str, settings: dict) -> bool | None:
    if "branches-ignore" in settings:
        patterns = _patterns(settings["branches-ignore"])
        if patterns is None:
            return None
        ignored = [_matches(pattern, branch) for pattern in patterns]
        return None if None in ignored else not any(ignored)
    patterns = _patterns(settings.get("branches"))
    if patterns is None:
        return None
    allowed = None
    for pattern in patterns or ["**"]:
        matched = _matches(pattern.removeprefix("!"), branch)
        if matched is None:
            return None
        if matched:
            allowed = not pattern.startswith("!")
    return bool(allowed)


def _filter_allows(branch: str, settings: object) -> bool | None:
    """Whether a pull_request trigger runs when a pull request into ``branch`` is opened or updated; ``None`` when
    it cannot be decided (a path filter depends on each pull request's files)."""
    if not isinstance(settings, dict):
        return True
    types = settings.get("types")
    if types is not None:
        types = [types] if isinstance(types, str) else types
        if not isinstance(types, list):
            return None
        if not PULL_REQUEST_UPDATES.intersection(str(kind) for kind in types):
            return False
    allowed = _branch_allows(branch, settings)
    if allowed is not False and ("paths" in settings or "paths-ignore" in settings):
        return None
    return allowed


def workflow_runs_on_pull_requests_into(document: object, branch: str) -> bool | None:
    if not isinstance(document, dict):
        return False
    # YAML 1.1 reads a bare ``on`` key as True.
    triggers = document.get("on", document.get(True))
    if isinstance(triggers, str):
        triggers = [triggers]
    if isinstance(triggers, list):
        return any(event in ("pull_request", "pull_request_target") for event in triggers)
    if isinstance(triggers, dict):
        decisions = [_filter_allows(branch, triggers[event])
                     for event in ("pull_request", "pull_request_target") if event in triggers]
        return True if True in decisions else None if None in decisions else False
    return False


async def _workflows_at(repo_path: str, ref: str) -> dict[str, str] | None:
    """The workflow files at ``ref``: ``{}`` for a readable ref without workflows, ``None`` when it is unreadable."""
    git = ("git", "-C", repo_path, "-c", f"safe.directory={repo_path}")
    if await read_command(*git, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}") is None:
        return None
    listing = await read_command(*git, "ls-tree", "--name-only", ref, "--", ".github/workflows/")
    if listing is None:
        return None
    workflows = {}
    for path in listing.splitlines():
        if path.endswith((".yml", ".yaml")):
            text = await read_command(*git, "show", f"{ref}:{path}")
            if text is None:
                return None
            workflows[path.rsplit("/", 1)[-1]] = text
    return workflows


async def _ci_on_base(ctx: CheckContext) -> list[Reading]:
    async def judge(item: Scope) -> Reading:
        branch, problem = await _base_branch_name(ctx, item)
        if problem is not None:
            return problem
        workflows = await _workflows_at(item.scope.repo_path, f"refs/remotes/origin/{branch}")
        if workflows is None:
            return Reading("unknown", "The base branch's workflows could not be read from the checkout",
                           {"branch": branch}, subject=item.subject)
        triggering, undecided = [], []
        for name, text in sorted(workflows.items()):
            try:
                document = yaml.safe_load(text)
            except yaml.YAMLError:
                undecided.append(name)
                continue
            runs = workflow_runs_on_pull_requests_into(document, branch)
            (triggering if runs else undecided if runs is None else []).append(name)
        if not triggering and undecided:
            return Reading("unknown", "A workflow's pull request filter could not be evaluated",
                           {"branch": branch, "workflows": ", ".join(undecided)}, subject=item.subject)
        if not triggering:
            # Quote the YAML scalar and escape GitHub's branch-pattern syntax.
            pattern = re.sub(r"([\\*?+\[!])", r"\\\1", branch)
            trigger = "on:\n  pull_request:\n    branches:\n      - " + json.dumps(pattern, ensure_ascii=False)
            return Reading("fail", "No CI workflow runs on pull requests into the base branch",
                           {"branch": branch, "workflows": str(len(workflows))},
                           Fix(kind="command", text=trigger),
                           item.subject)
        return Reading("pass", "A CI workflow runs on pull requests into the base branch",
                       {"branch": branch, "workflows": ", ".join(triggering)}, subject=item.subject)
    return await per_scope(ctx, judge)


async def _agent_token_rights(ctx: CheckContext) -> list[Reading]:
    async def judge(item: Scope) -> Reading:
        # The controller's credential stands for the agents only in Quick start with a token: Dedicated agents and
        # App installations use credentials the controller does not hold.
        if ctx.layout.layout.mode == "dedicated" or item.scope.github_auth_mode == "app":
            return Reading("unknown", "The agents' GitHub credential cannot be measured from the controller",
                           {"mode": ctx.layout.layout.mode, "auth": item.scope.github_auth_mode}, subject=item.subject)
        repository, problem = await _repository(ctx, item, retry_fix=Fix(
            kind="action", action_id="refresh_checks",
            text="Resolve the GitHub read problem, then refresh the installation checks.",
        ))
        if problem is not None:
            return problem
        permissions = repository.get("permissions")
        admin = permissions.get("admin") if isinstance(permissions, dict) else None
        if not isinstance(admin, bool):
            return Reading("unknown", "GitHub did not report the credential's admin right", subject=item.subject)
        if admin:
            return Reading("warn", "The agents' GitHub credential has admin rights on the repository",
                           {"repository": item.repository},
                           Fix(kind="info", text="Use a credential limited to write access for the agents."),
                           item.subject)
        return Reading("pass", "The agents' GitHub credential has no admin rights", subject=item.subject)
    return await per_scope(ctx, judge)


CHECKS = (
    MachineCheck("git.safe_directory", _safe_directory, frozenset({"agent_user"})),
    MachineCheck("github.auth", _auth),
    MachineCheck("github.repo_fetchable", _repo_fetchable),
    MachineCheck("github.base_branch", _base_branch),
    MachineCheck("github.ci_on_base", _ci_on_base, required_modes=RECOMMENDED),
    MachineCheck("github.agent_token_rights", _agent_token_rights, required_modes=RECOMMENDED),
)
