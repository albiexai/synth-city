"""Verify the installation's declared users, workspace and tooling."""
from __future__ import annotations

import asyncio
from collections import deque
import errno
import grp
import os
import pwd
import re
import stat
import sys
from pathlib import Path

from app.services.installation.engine import CheckContext, Fix
from app.services.installation.layout import supervisor_stream_directory_matches

from . import RECOMMENDED, MachineCheck, Reading, effective_agent_user, read_command, read_tmux


async def _mode(ctx: CheckContext) -> Reading:
    return Reading("pass", "Installation mode is known", {"mode": ctx.layout.layout.mode})


def _accounts(ctx: CheckContext) -> Reading:
    layout = ctx.layout.layout
    try:
        controller = pwd.getpwnam(layout.controller_user)
        agent = pwd.getpwnam(effective_agent_user(ctx))
        if layout.mode == "dedicated":
            if 0 in {controller.pw_uid, agent.pw_uid} or controller.pw_uid == agent.pw_uid:
                return Reading("fail", "Dedicated mode needs distinct non-root controller and agent accounts")
            if not layout.shared_group:
                return Reading("fail", "The Dedicated layout needs a shared group")
            grp.getgrnam(layout.shared_group)
    except KeyError:
        return Reading("fail", "An installation account or shared group does not exist")
    except OSError:
        return Reading("unknown", "Installation accounts could not be read")
    return Reading("pass", "Installation accounts exist")


async def _users(ctx: CheckContext) -> Reading:
    return await asyncio.to_thread(_accounts, ctx)


def _inspect_work_root(ctx: CheckContext) -> Reading:
    layout = ctx.layout.layout
    try:
        info = layout.work_root.stat()
        owner = pwd.getpwnam(layout.controller_user)
        group = grp.getgrnam(layout.shared_group) if layout.mode == "dedicated" and layout.shared_group else None
    except FileNotFoundError:
        # Nothing in Quick start mode uses the folder. A folder that a layout file names must exist in both modes.
        if layout.mode == "quick_start" and ctx.layout.source == "derived":
            return Reading("pass", "Quick start does not use a workspace root")
        return Reading("fail", "The workspace root does not exist")
    except (KeyError, OSError):
        return Reading("unknown", "Workspace ownership could not be read")

    dedicated = layout.mode == "dedicated"
    usable = stat.S_ISDIR(info.st_mode) and info.st_uid == owner.pw_uid
    if dedicated:
        usable = usable and group is not None and info.st_gid == group.gr_gid and bool(info.st_mode & stat.S_ISGID)
    evidence = {"owner_uid": str(info.st_uid), "group_gid": str(info.st_gid), "mode": oct(stat.S_IMODE(info.st_mode))}
    if not usable or not os.access(layout.work_root, os.R_OK | os.W_OK | os.X_OK):
        return Reading("fail", "Workspace root permissions do not match the layout", evidence)
    if dedicated:
        try:
            stream = layout.supervisor_stream_dir.lstat()
        except FileNotFoundError:
            return Reading("fail", "The Supervisor stream directory does not exist")
        except OSError:
            return Reading("unknown", "Supervisor stream directory permissions could not be read")
        assert group is not None
        if not supervisor_stream_directory_matches(stream, owner.pw_uid, group.gr_gid):
            return Reading("fail", "Supervisor stream directory permissions do not match the layout")
        try:
            blocked = _first_blocked_folder(layout.supervisor_stream_dir, pwd.getpwnam(layout.agent_user))
        except (KeyError, OSError):
            return Reading("unknown", "Agent access to the Supervisor stream directory could not be read")
        if blocked is not None:
            folder, info = blocked
            return Reading("fail", "The agent user cannot reach the Supervisor stream directory", {
                "blocked_folder": str(folder), "owner_uid": str(info.st_uid), "group_gid": str(info.st_gid),
                "mode": oct(stat.S_IMODE(info.st_mode)),
            })
    return Reading("pass", "Workspace root is usable", evidence)


# Read through one name so tests can stand in for folders outside their temporary tree.
_folder_stat = os.stat


def _first_blocked_folder(path: Path, agent: pwd.struct_passwd) -> tuple[Path, os.stat_result] | None:
    """The first folder on the path the agent user cannot traverse (#2568); OSError when one cannot be read."""
    groups = set(os.getgrouplist(agent.pw_name, agent.pw_gid))
    absolute = path.absolute()
    current = Path(absolute.anchor)
    pending = deque(absolute.parts[1:])
    folders = {current: None}
    links_followed = 0
    # Follow the same directory components as the stream writer, retaining
    # intermediate directories when expanding links or processing '..'.
    while pending:
        part = pending.popleft()
        if part == "..":
            current = current.parent
        else:
            candidate = current / part
            info = candidate.lstat()
            if stat.S_ISLNK(info.st_mode):
                links_followed += 1
                if links_followed > 40:  # Linux pathname link traversal limit.
                    raise OSError(errno.ELOOP, "Too many symbolic links", candidate)
                target = candidate.readlink()
                if target.is_absolute():
                    current = Path(target.anchor)
                    folders[current] = None
                    pending.extendleft(reversed(target.parts[1:]))
                else:
                    pending.extendleft(reversed(target.parts))
                continue
            if not stat.S_ISDIR(info.st_mode):
                raise NotADirectoryError(errno.ENOTDIR, "Expected a directory", candidate)
            current = candidate
        folders[current] = None
    for folder in folders:
        info = _folder_stat(folder)
        if info.st_uid == agent.pw_uid:
            allowed = info.st_mode & stat.S_IXUSR
        elif info.st_gid in groups:
            allowed = info.st_mode & stat.S_IXGRP
        else:
            allowed = info.st_mode & stat.S_IXOTH
        if not allowed:
            return folder, info
    return None


async def _work_root(ctx: CheckContext) -> Reading:
    return await asyncio.to_thread(_inspect_work_root, ctx)


async def _versions(ctx: CheckContext) -> Reading:
    node, git, tmux = await asyncio.gather(
        read_command("node", "--version"), read_command("git", "--version"), read_tmux(ctx, "-V"),
    )
    evidence = {"Python": ".".join(str(part) for part in sys.version_info[:3])}
    minimum_failed = sys.version_info[:2] < (3, 11)
    unavailable = False
    for tool, output in (("Node.js", node), ("Git", git), ("tmux", tmux)):
        version = re.search(r"(?<!\d)(\d+)\.(\d+)(?:\.(\d+))?", output or "")
        if version is None:
            unavailable = True
            continue
        evidence[tool] = version[0]
        if tool == "Node.js":
            minimum_failed = minimum_failed or tuple(int(part) for part in version.groups()[:2]) < (22, 12)
    if minimum_failed:
        return Reading("fail", "A tool is below the supported version", evidence)
    if unavailable:
        return Reading("unknown", "A tool version could not be read", evidence)
    return Reading("pass", "Tool versions meet the documented requirements", evidence)


async def _agent_user(ctx: CheckContext) -> Reading:
    declared = ctx.layout.layout.agent_user
    effective = effective_agent_user(ctx)
    if effective != declared:
        return Reading(
            "warn", "Configured harness user differs from the layout", {"effective_agent_user": effective},
            Fix(kind="info", text="Reconcile the harness agent user setting with the installation layout."),
        )
    return Reading("pass", "The harness user matches the layout")


CHECKS = (
    MachineCheck("layout.mode", _mode, frozenset({"mode"})),
    MachineCheck("layout.users", _users, frozenset({"mode", "agent_user", "controller_user", "shared_group"})),
    MachineCheck("layout.work_root", _work_root,
                 frozenset({"mode", "controller_user", "agent_user", "shared_group", "work_root", "state_dir"})),
    MachineCheck("layout.tool_versions", _versions, frozenset({"mode", "install_root"})),
    MachineCheck("layout.agent_user_consistent", _agent_user, frozenset({"agent_user"}), required_modes=RECOMMENDED),
)
