"""Git and GitHub checks: safe.directory for each workspace, GitHub access, the base branch and CI on it."""
from __future__ import annotations

import asyncio
import os
import pwd
import re
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import AgentTeamPreset, AgentTeamSlot, GithubWorkspace, TeamGithubScope
from app.services.github_client import GithubClient, GithubClientResponseError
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
    return list(await asyncio.gather(*(judge(scope) for scope in scopes)))


def github_client(token: str | None) -> GithubClient:
    """The client for one scope's reads. Tests replace it with a MockTransport-backed client."""
    return GithubClient(token=token)


async def _scope_token(scope: TeamGithubScope, ctx: CheckContext) -> str | None:
    if scope.github_auth_mode == "app":
        from app.services.github_approval_service import GithubApprovalService
        return await GithubApprovalService.github_read_token(scope)
    return ctx.settings.github_token


async def github_read(ctx: CheckContext, item: Scope,
                      read: Callable[[GithubClient, str | None], Awaitable[object]],
                      ) -> tuple[object | None, Reading | None]:
    """One bounded GitHub read for a scope: its value, or the reading that explains why there is none."""
    try:
        async with asyncio.timeout(GITHUB_TIMEOUT_SECONDS):
            token = await _scope_token(item.scope, ctx)
            return await read(github_client(token), token), None
    except httpx.HTTPStatusError as exc:
        rate_limited = exc.response.status_code == 429 or exc.response.headers.get("x-ratelimit-remaining") == "0"
        if exc.response.status_code in (403, 404) and not rate_limited:
            return None, Reading("fail", "GitHub refused the read for this repository",
                                 {"repository": item.repository, "status": str(exc.response.status_code)},
                                 Fix(kind="info", text="Give the configured GitHub credential read access to "
                                                       f"{item.repository}."), item.subject)
        reason = "rate_limited" if rate_limited else f"http_{exc.response.status_code}"
        return None, Reading("unknown", "GitHub could not be read", {"reason": reason}, subject=item.subject)
    except (TimeoutError, httpx.HTTPError, GithubClientResponseError) as exc:
        return None, Reading("unknown", "GitHub could not be read", {"error": type(exc).__name__},
                             subject=item.subject)


async def _repository(ctx: CheckContext, item: Scope) -> tuple[dict | None, Reading | None]:
    return await github_read(ctx, item, lambda client, token: client.get_repository(
        item.scope.repo_owner, item.scope.repo_name, token=token))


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

async def _safe_directories(gitconfig: Path) -> list[str] | None:
    """The safe.directory entries of one gitconfig file; ``None`` when it exists but cannot be read."""
    exists = await asyncio.to_thread(gitconfig.exists)
    if not exists:
        return []
    if not await asyncio.to_thread(os.access, gitconfig, os.R_OK):
        return None
    output = await read_command("git", "config", "--file", str(gitconfig), "--get-all", "safe.directory")
    return [] if output is None else [line for line in output.splitlines() if line]


async def _safe_directory(ctx: CheckContext) -> list[Reading]:
    scopes = await read_database(ctx, _load_scopes)
    if scopes is None:
        return [Reading("unknown", DATABASE_UNAVAILABLE)]
    paths = sorted({path for item in scopes for path in (item.scope.repo_path, *item.workspaces)})
    users = [(os.getuid(), Path.home(), "")]
    if ctx.layout.layout.mode == "dedicated":
        agent = effective_agent_user(ctx)
        try:
            entry = await asyncio.to_thread(pwd.getpwnam, agent)
        except KeyError:
            return [Reading("unknown", "The agent user does not exist", {"agent_user": agent})]
        users.append((entry.pw_uid, Path(entry.pw_dir), f"sudo -u {shlex.quote(agent)} -H "))
    configured = [await _safe_directories(home / ".gitconfig") for _uid, home, _prefix in users]

    readings = []
    for path in paths:
        try:
            owner = (await asyncio.to_thread(os.stat, path)).st_uid
        except OSError:
            readings.append(Reading("unknown", "The workspace could not be read", subject=path))
            continue
        missing, unreadable = [], False
        for (uid, _home, prefix), entries in zip(users, configured, strict=True):
            if uid == owner:
                continue
            if entries is None:
                unreadable = True
            elif "*" not in entries and path not in entries:
                missing.append(f"{prefix}git config --global --add safe.directory {shlex.quote(path)}")
        if missing:
            readings.append(Reading("fail", "Git will refuse this workspace as dubious ownership", {},
                                    Fix(kind="command", text="\n".join(missing)), path))
        elif unreadable:
            readings.append(Reading("unknown", "A user's git configuration could not be read", subject=path))
        else:
            readings.append(Reading("pass", "Git trusts this workspace for every user", subject=path))
    return readings


# -- github.* -------------------------------------------------------------------------------------------------

def _auth_configured(scope: TeamGithubScope, ctx: CheckContext) -> bool:
    settings = ctx.settings
    app = bool(settings.github_app_id and settings.github_app_private_key_path and settings.github_app_bot_login)
    if scope.github_auth_mode == "app":
        return app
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


def _glob(pattern: str) -> re.Pattern:
    """GitHub's branch filter globs: ``*`` stays within one path segment, ``**`` crosses segments."""
    parts = re.split(r"(\*\*|\*|\?)", pattern)
    regex = "".join({"**": ".*", "*": "[^/]*", "?": "[^/]"}.get(part, re.escape(part)) for part in parts)
    return re.compile(f"{regex}\\Z")


def _filter_allows(branch: str, settings: object) -> bool:
    if not isinstance(settings, dict):
        return True
    if "branches-ignore" in settings:
        return not any(_glob(str(pattern)).match(branch) for pattern in settings["branches-ignore"] or [])
    allowed = None
    for pattern in settings.get("branches") or ["**"]:
        pattern = str(pattern)
        negated = pattern.startswith("!")
        if _glob(pattern.removeprefix("!")).match(branch):
            allowed = not negated
    return bool(allowed)


def workflow_runs_on_pull_requests_into(document: object, branch: str) -> bool:
    if not isinstance(document, dict):
        return False
    # YAML 1.1 reads a bare ``on`` key as True.
    triggers = document.get("on", document.get(True))
    if isinstance(triggers, str):
        triggers = [triggers]
    if isinstance(triggers, list):
        return any(event in ("pull_request", "pull_request_target") for event in triggers)
    if isinstance(triggers, dict):
        return any(_filter_allows(branch, triggers[event])
                   for event in ("pull_request", "pull_request_target") if event in triggers)
    return False


async def _workflows_at(repo_path: str, ref: str) -> dict[str, str] | None:
    git = ("git", "-C", repo_path, "-c", f"safe.directory={repo_path}")
    listing = await read_command(*git, "ls-tree", "--name-only", f"{ref}:.github/workflows")
    if listing is None:
        return None
    workflows = {}
    for name in listing.splitlines():
        if name.endswith((".yml", ".yaml")):
            text = await read_command(*git, "show", f"{ref}:.github/workflows/{name}")
            if text is None:
                return None
            workflows[name] = text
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
        triggering = []
        for name, text in sorted(workflows.items()):
            try:
                document = yaml.safe_load(text)
            except yaml.YAMLError:
                continue
            if workflow_runs_on_pull_requests_into(document, branch):
                triggering.append(name)
        if not triggering:
            return Reading("fail", "No CI workflow runs on pull requests into the base branch",
                           {"branch": branch, "workflows": str(len(workflows))},
                           Fix(kind="info", text=f"Add {branch} to a workflow's pull_request branches."),
                           item.subject)
        return Reading("pass", "A CI workflow runs on pull requests into the base branch",
                       {"branch": branch, "workflows": ", ".join(triggering)}, subject=item.subject)
    return await per_scope(ctx, judge)


async def _agent_token_rights(ctx: CheckContext) -> list[Reading]:
    async def judge(item: Scope) -> Reading:
        repository, problem = await _repository(ctx, item)
        if problem is not None:
            return problem
        permissions = repository.get("permissions")
        if not isinstance(permissions, dict):
            return Reading("unknown", "GitHub did not report the credential's repository rights", subject=item.subject)
        if permissions.get("admin") is True:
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
