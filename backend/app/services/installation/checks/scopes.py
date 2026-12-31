"""Scope checks: labels, auto merge requirements, Supervisor, first campaign and workspaces."""
from __future__ import annotations

import asyncio
import grp
import os
import re
import shlex
import stat
import threading
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import GithubWorkItem, GithubWorkspace, TeamGithubScope
from app.models.schemas import DEFAULT_HEAD_VERIFIER_ROLES, ROLE_TRIM
from app.services.github_dispatch_service import _ineligible_owner
from app.services.installation.engine import CheckContext, Fix
from app.services.ready_list_service import has_ready_label

from . import DATABASE_UNAVAILABLE, DEDICATED, RECOMMENDED, MachineCheck, Reading, read_database
from .git_github import Scope, github_read, per_scope

FIRST_CAMPAIGN_DAILY_CAP = 10
# #2434: entries examined per dispatch worktree before the group-write count stops.
GROUP_WRITE_ENTRY_LIMIT = 100_000
# #3545: the word "ready" on its own, as in "lane-b-ready" or "Ready for B", not as in "already".
READY_WORD = re.compile(r"(?<![a-z])ready(?![a-z])", re.IGNORECASE)
READY_HINT_LIMIT = 10


async def _labels(ctx: CheckContext, item: Scope) -> tuple[set[str] | None, Reading | None]:
    labels, problem = await github_read(
        ctx, item, lambda client, _token: client.list_repo_labels(item.scope.repo_owner, item.scope.repo_name),
        operation="github.labels",
    )
    return (set(labels) if labels is not None else None), problem


def _other_ready_labels_hint(labels: set[str], own: str) -> dict[str, str]:
    """#3545: the labels that another factory could use. A hint for a person: it never changes the state."""
    others = sorted((name for name in labels if READY_WORD.search(name) and not has_ready_label([name], own)),
                    key=str.casefold)
    if not others:
        return {}
    hint = {"other_ready_looking_labels": ", ".join(others[:READY_HINT_LIMIT])}
    if len(others) > READY_HINT_LIMIT:
        hint["omitted_labels"] = str(len(others) - READY_HINT_LIMIT)
    return hint | {"note": "The factory cannot know whose these labels are."}


async def _ready_label(ctx: CheckContext) -> list[Reading]:
    async def judge(item: Scope) -> Reading:
        labels, problem = await _labels(ctx, item)
        if problem is not None:
            return problem
        label = item.scope.dispatch_label
        if not has_ready_label(labels, label):
            command = f"gh label create {shlex.quote(label)} -R {shlex.quote(item.repository)}"
            return Reading("fail", "The ready label does not exist on GitHub", {"label": label},
                           Fix(kind="command", text=command), item.subject)
        return Reading("pass", "The ready label exists", {"label": label} | _other_ready_labels_hint(labels, label),
                       subject=item.subject)
    return await per_scope(ctx, judge)


async def _lane_labels(ctx: CheckContext) -> list[Reading]:
    async def judge(item: Scope) -> Reading:
        # The builders dispatch may route to (#1064), keyed by slot so equal display names stay distinct.
        lanes = {slot.id: [str(label) for label in slot.area_labels or []] for slot in item.slots
                 if not _ineligible_owner(slot, item.preset.leader_slot_id)}
        if not any(lanes.values()):
            return Reading("pass", "No builder has lane labels", subject=item.subject)
        labels, problem = await _labels(ctx, item)
        if problem is not None:
            return problem
        unmatched = [f"slot {slot_id}: {', '.join(wanted)}" for slot_id, wanted in sorted(lanes.items())
                     if wanted and not labels.intersection(wanted)]
        if unmatched:
            return Reading("fail", "A member's lane labels match no label in the repository",
                           {"unmatched": "; ".join(unmatched)},
                           Fix(kind="info", text="Create the lane labels on GitHub, or change the members' lanes."),
                           item.subject)
        return Reading("pass", "Every member's lane labels exist", subject=item.subject)
    return await per_scope(ctx, judge)


async def _auto_merge_requirements(ctx: CheckContext) -> list[Reading]:
    from app.services.factory_delivery_policy import scope_policy

    async def judge(item: Scope) -> Reading:
        if item.scope.merge_policy != "auto":
            return Reading("pass", "Auto merge is off", subject=item.subject)
        # Head acceptance's selection: the configured roles replace the default, and the Leader never verifies.
        configured = item.scope.verifier_roles
        roles = set(DEFAULT_HEAD_VERIFIER_ROLES if configured is None else configured)
        missing = []
        if not any((slot.role or "").strip(ROLE_TRIM).lower() in roles and slot.id != item.preset.leader_slot_id
                   for slot in item.slots):
            missing.append("an enabled verifier")
        if not scope_policy(item.scope).required_checks:
            missing.append("required checks")
        if missing:
            return Reading("fail", "Auto merge is on without " + " and ".join(missing), {"missing": ", ".join(missing)},
                           Fix(kind="info", text="Enable a verifier and set the required checks, or turn auto merge "
                                                 "off."), item.subject)
        return Reading("pass", "Auto merge has a verifier and required checks", subject=item.subject)
    return await per_scope(ctx, judge)


async def _supervisor_bound(ctx: CheckContext) -> list[Reading]:
    async def judge(item: Scope) -> Reading:
        if item.preset.autonomy_enabled and item.preset.supervisor_actor_id is None:
            return Reading("warn", "No Supervisor is bound to a team with autonomy on",
                           fix=Fix(kind="info", text="Bind a Supervisor to the team on the Teams page."),
                           subject=item.subject)
        return Reading("pass", "A Supervisor is bound, or autonomy is off", subject=item.subject)
    return await per_scope(ctx, judge)


async def _first_campaign_caution(ctx: CheckContext) -> list[Reading]:
    async def merged_scopes(session: AsyncSession) -> set[int]:
        return set((await session.scalars(select(GithubWorkItem.scope_id).where(
            GithubWorkItem.dispatch_status == "merged").distinct())).all())

    merged = await read_database(ctx, merged_scopes)
    if merged is None:
        return [Reading("unknown", DATABASE_UNAVAILABLE)]

    async def judge(item: Scope) -> Reading:
        scope = item.scope
        risky = scope.merge_policy == "auto" or scope.max_auto_merges_per_day > FIRST_CAMPAIGN_DAILY_CAP
        if risky and scope.id not in merged:
            return Reading("warn", "Auto merge or a high daily cap on the team's first campaign",
                           {"merge_policy": scope.merge_policy, "max_auto_merges_per_day":
                            str(scope.max_auto_merges_per_day)},
                           Fix(kind="info", text="Start with human merges and a daily cap of 10 or less."),
                           item.subject)
        return Reading("pass", "No first-campaign merge risk", subject=item.subject)
    return await per_scope(ctx, judge)


async def _usable_workspace(ctx: CheckContext) -> list[Reading]:
    from app.services.github_workspace_readiness import read_workspace_readiness

    async def states(session: AsyncSession) -> dict[int, list[tuple[str, str | None]]]:
        scopes = (await session.scalars(select(TeamGithubScope).where(TeamGithubScope.enabled.is_(True)))).all()
        return {scope.id: [(row.state, row.reason) for row in (await read_workspace_readiness(session, scope)).workspaces]
                for scope in scopes}

    readiness = await read_database(ctx, states)
    if readiness is None:
        return [Reading("unknown", DATABASE_UNAVAILABLE)]

    async def judge(item: Scope) -> Reading:
        rows = readiness.get(item.scope.id, [])
        usable = sum(state in ("free", "leased") for state, _reason in rows)
        if not usable:
            reasons = sorted({reason for _state, reason in rows if reason}) or ["no_workspace"]
            return Reading("fail", "The scope has no usable dispatch workspace", {"reasons": ", ".join(reasons)},
                           Fix(kind="action", action_id="refresh_checks",
                               text="Add or repair a dispatch workspace for the scope, then refresh installation checks."),
                           item.subject)
        return Reading("pass", "The scope has a usable dispatch workspace", {"usable": str(usable)},
                       subject=item.subject)
    return await per_scope(ctx, judge)


def _group_writable(info: os.stat_result, gid: int) -> bool:
    if info.st_gid != gid or not info.st_mode & stat.S_IWGRP:
        return False
    return not stat.S_ISDIR(info.st_mode) or bool(info.st_mode & stat.S_IXGRP)


_FOLDER_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class _Listing(Protocol):
    """A lazy folder listing, as ``os.scandir`` returns."""

    def __next__(self) -> os.DirEntry[str]: ...

    def close(self) -> None: ...


def _open_checked_folder(name: str, parent: int, checked: os.stat_result) -> tuple[int, _Listing] | None:
    """Open the folder that was checked and start a lazy listing of it, or ``None`` when it changed after the
    check or cannot be read."""
    try:
        folder = os.open(name, _FOLDER_FLAGS, dir_fd=parent)
    except OSError:
        return None
    try:
        opened = os.fstat(folder)
        # A link or another folder swapped in after the check is a different inode: its contents are not read.
        if (opened.st_dev, opened.st_ino) != (checked.st_dev, checked.st_ino):
            raise OSError("the folder changed after its check")
        return folder, os.scandir(folder)
    except OSError:
        os.close(folder)
        return None


class _WalkStopped(Exception):
    """The check ended before the walk did. A stopped walk has no result."""


def _end_if_stopped(stop: threading.Event) -> None:
    if stop.is_set():
        raise _WalkStopped


def _count_group_unwritable(root: str, gid: int, limit: int, stop: threading.Event) -> tuple[int, int, int, bool]:
    """(entries the group cannot write, entries checked, folders or entries not read, whether the limit stopped it).

    Each folder is listed lazily through a descriptor bound to the entry that was checked, so the walk never follows
    a symbolic link or leaves the worktree, and the limit also bounds how much of any listing is read. Every entry
    named ``.git`` is skipped. A folder that cannot be opened or listed, or that changed after its check, is counted
    as not read, so the caller never reports a complete pass. ``stop`` is read before the folder and before each
    entry; a set ``stop`` raises and closes every folder.
    """
    _end_if_stopped(stop)
    stack: list[tuple[int, _Listing | None]] = [(os.open(root, _FOLDER_FLAGS), None)]
    try:
        top = stack[0][0]
        info = os.fstat(top)
        entries, checked, unread = int(not _group_writable(info, gid)), 1, 0
        try:
            stack[0] = (top, os.scandir(top))
        except OSError:
            unread += 1
        while stack:
            _end_if_stopped(stop)
            folder, listing = stack[-1]
            try:
                entry = next(listing, None) if listing is not None else None
            except OSError:  # the listing failed part way
                unread += 1
                entry = None
            if entry is None:
                stack.pop()
                _close_listing(folder, listing)
                continue
            if entry.name == ".git":
                continue
            if checked >= limit:
                return entries, checked, unread, True
            checked += 1
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                unread += 1
                continue
            if stat.S_ISLNK(info.st_mode):
                continue
            entries += not _group_writable(info, gid)
            if stat.S_ISDIR(info.st_mode):
                opened = _open_checked_folder(entry.name, folder, info)
                if opened is None:
                    unread += 1
                else:
                    stack.append(opened)
        return entries, checked, unread, False
    finally:
        for folder, listing in stack:
            _close_listing(folder, listing)


def _close_listing(folder: int, listing: _Listing | None) -> None:
    if listing is not None:
        listing.close()
    os.close(folder)


def _judge_group_write(
    workspace_id: int, scope_id: int, path: str, gid: int, stop: threading.Event,
) -> Reading:
    subject = f"workspace:{workspace_id}"
    evidence = {"path": path, "scope_id": str(scope_id)}
    try:
        entries, checked, unread, limited = _count_group_unwritable(path, gid, GROUP_WRITE_ENTRY_LIMIT, stop)
    except OSError:
        return Reading("unknown", "The dispatch workspace could not be read", evidence, subject=subject)
    evidence["checked"] = str(checked)
    if unread:
        evidence["unread"] = str(unread)
    if limited:
        evidence.update(limit_reached="true", limit=str(GROUP_WRITE_ENTRY_LIMIT))
    if entries:
        evidence["entries"] = str(entries)
        summary = "A dispatch workspace has entries the shared group cannot write"
        if limited:
            summary += "; counting stopped at the entry limit"
        return Reading("warn", summary, evidence, Fix(kind="info", text=(
            "A workspace reset restores group access to files the agent user owns; "
            "other entries need an administrator."
        )), subject)
    if limited:
        return Reading("unknown", "Counting stopped at the entry limit before the whole workspace was checked",
                       evidence, subject=subject)
    if unread:
        return Reading("unknown", "Part of the dispatch workspace could not be read", evidence, subject=subject)
    return Reading("pass", "The shared group can write every workspace entry", evidence, subject=subject)


def _judge_group_writes(workspaces: list[tuple[int, int, str]], gid: int, stop: threading.Event) -> list[Reading]:
    """One folder after the other. Walks side by side hinder each other and slow the controller down (#3522)."""
    return [_judge_group_write(workspace_id, scope_id, path, gid, stop)
            for workspace_id, scope_id, path in workspaces]


async def _workspace_group_write(ctx: CheckContext) -> list[Reading]:
    """#2434: report dispatch-pool worktrees with entries the Dedicated shared group cannot write. Read-only."""
    async def rows(session: AsyncSession) -> list[tuple[int, int, str]]:
        return list((await session.execute(
            select(GithubWorkspace.id, GithubWorkspace.scope_id, GithubWorkspace.path)
            .join(TeamGithubScope, TeamGithubScope.id == GithubWorkspace.scope_id)
            .where(  # the dispatch pool only: no primary checkout or manual workspace
                GithubWorkspace.kind == "worktree", GithubWorkspace.enabled.is_(True),
                GithubWorkspace.dispatchable.is_(True), TeamGithubScope.enabled.is_(True),
            )
            .order_by(GithubWorkspace.id),
        )).all())

    workspaces = await read_database(ctx, rows)
    if workspaces is None:
        return [Reading("unknown", DATABASE_UNAVAILABLE)]
    try:
        gid = grp.getgrnam(ctx.layout.layout.shared_group or "").gr_gid
    except KeyError:
        return [Reading("unknown", "The shared group could not be read")]
    stop = threading.Event()
    try:
        return await asyncio.to_thread(_judge_group_writes, workspaces, gid, stop)
    finally:
        stop.set()  # a thread cannot be cancelled: after the time limit or a controller stop, the walk ends itself


CHECKS = (
    MachineCheck("scope.ready_label", _ready_label),
    MachineCheck("scope.lane_labels", _lane_labels),
    MachineCheck("scope.auto_merge_requirements", _auto_merge_requirements),
    MachineCheck("scope.supervisor_bound", _supervisor_bound, required_modes=RECOMMENDED),
    MachineCheck("scope.first_campaign_caution", _first_campaign_caution, required_modes=RECOMMENDED),
    MachineCheck("scope.usable_workspace", _usable_workspace),
    MachineCheck("scope.workspace_group_write", _workspace_group_write, modes=DEDICATED, required_modes=RECOMMENDED),
)
