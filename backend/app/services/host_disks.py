"""Find the disks that hold the watched folders (#3440). It never guesses: what it cannot prove is unknown.

The process that reads the disks (#3441) calls this. Only `locate` touches a folder, one at a time, so that the
caller can put a time limit on each. It names each disk before it touches it, so that the caller can stop it there.
"""
import errno
import os
import pwd
import re
import stat
import subprocess
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import NamedTuple

from sqlalchemy.engine import make_url
from sqlalchemy.util import asbool

from app.services.installation.layout import LayoutResult
from app.services.supervisor_sessions.tmux import _tmux_errors, supervisor_tmux_command

SYSTEM_FOLDERS = ("/tmp", "/var/tmp", "/dev/shm")
_PROC = "/proc"


class Folder(NamedTuple):
    role: str
    path: Path | None  # None: no path on this computer is known
    optional: bool = False  # a default that is left out when it does not exist


class Mount(NamedTuple):
    id: int
    parent: int
    device: str  # major:minor, which names the disk
    root: str  # the folder of the filesystem that is mounted
    point: str
    filesystem: str
    source: str = ""  # for a Windows drive its letter, as in "C:\\"


class FolderDisk(NamedTuple):
    role: str
    path: Path | None
    device: str | None  # None: unknown
    filesystem: str | None
    reason: str | None  # why it is unknown


class Disk(NamedTuple):
    device: str | None
    filesystem: str | None
    folders: tuple[FolderDisk, ...]
    main: bool  # holds the factory's data folder


def _database_file(database_url: str) -> Path | None:
    from app.services.installation.checks.services import _database_path

    url = make_url(database_url)
    path = _database_path(url, url.get_backend_name() == "sqlite" and asbool(url.query.get("uri", False)))
    return path.absolute() if path is not None else None


def _declared(found: LayoutResult, field: str):
    """A field of the layout, or None: a value that stands in for an unreadable one would be a guess."""
    broken = {error.partition(":")[0] for error in found.errors}
    return None if broken & {"layout", field} else getattr(found.layout, field)


def agent_account(found: LayoutResult, harness_user: str | None) -> str | None:
    return harness_user or _declared(found, "agent_user")


def watched_folders(found: LayoutResult, *, database_url: str, harness_user: str | None = None,
                    workspaces: Iterable[str] = (), added: Iterable[str] = ()) -> list[Folder]:
    """The folders to watch. `workspaces` are the registered ones, `added` those of an admin."""
    layout = found.layout
    try:
        agent = agent_account(found, harness_user)
        agent_home = Path(pwd.getpwnam(agent).pw_dir) if agent else None
    except KeyError:
        agent_home = None
    # Nothing in a quick start without a layout file has to make the work root.
    unused = found.source == "derived" and layout.mode == "quick_start"
    return [
        Folder("data", _declared(found, "state_dir")),
        Folder("database", _database_file(database_url)),
        # backup_service.get_backup_storage_dir makes this folder, so it is not called here.
        Folder("backups", Path.home() / ".albiex-synth-city" / "backups", optional=True),
        Folder("work_root", _declared(found, "work_root"), optional=unused),
        Folder("agent_home", agent_home),
        *(Folder("workspace", Path(path)) for path in workspaces),
        *(Folder("system", Path(path)) for path in SYSTEM_FOLDERS),
        *(Folder("added", Path(path)) for path in added),
    ]


def read_mounts(process: int | str) -> list[Mount] | None:
    """The mount table as this process sees it, or None when it cannot be read."""
    def plain(value: str) -> str:
        return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)

    try:
        mounts = []
        for line in Path(_PROC, str(process), "mountinfo").read_text(errors="surrogateescape").splitlines():
            left, _, right = line.partition(" - ")
            number, parent, device, root, point = left.split()[:5]
            filesystem, source = right.split()[:2]
            mounts.append(Mount(int(number), int(parent), device, plain(root), plain(point), filesystem, plain(source)))
    except (OSError, ValueError, IndexError):
        return None
    return mounts or None


def _tmux_processes(command: Sequence[str]) -> set[int] | None:
    """The server and pane processes of one tmux server: empty without a server, None when it cannot be read."""
    def run(*arguments: str):
        return subprocess.run([*command, *arguments], capture_output=True, text=True, timeout=5)

    try:
        answer, rows = run("list-panes", "-a", "-F", "#{pid} #{pane_pid}"), r"(?:[1-9][0-9]* [1-9][0-9]*\n)+"
        if answer.returncode:
            if answer.returncode != 1 or answer.stdout:
                return None
            errors = _tmux_errors(answer)  # without the warning that sudo can write first (#3575)
            error = errors[0] if len(errors) == 1 else ""
            absent = (re.fullmatch(r"no server running on (/.+)", error)
                      or re.fullmatch(r"error connecting to (/.+) \(No such file or directory\)", error))
            if absent:
                path = absent[1]
                # A trailing diagnostic or incomplete socket path does not prove absence.
                if (path.endswith("/") or path != path.rstrip()
                        or re.search(r"[\x00-\x1f\x7f]| \([^()]*\)(?: |$)", path)):
                    return None
                return set()
            if error != "no current target":
                return None
            # A server without sessions, as `tmux -D` runs (#3570). The text alone does not prove that.
            sessions = run("list-sessions", "-F", "#{session_id}")
            answer, rows = run("display-message", "-p", "#{pid}"), r"[1-9][0-9]*\n"
            if sessions.returncode or sessions.stdout or answer.returncode:
                return None
        # A cut or empty answer can leave out the pane with another view.
        if not re.fullmatch(rows, answer.stdout):
            return None
        return {int(value) for value in answer.stdout.split()}
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def agent_views(agent_user: str, found: LayoutResult | None = None) -> list[list[Mount]] | None:
    """Agent mount tables, None when unproven, or [] when the reader's own view may be used."""
    teams, supervisors = _tmux_processes(("tmux",)), _tmux_processes(supervisor_tmux_command(found))
    if teams is None or supervisors is None:
        return None
    try:
        uid = pwd.getpwnam(agent_user).pw_uid
        if not teams and not supervisors:
            # Native Quick start launches both servers as the controller account. No live view exists yet.
            if (found is not None and not found.errors and found.layout.mode == "quick_start"
                    and not found.layout.wsl and uid == os.geteuid()
                    and pwd.getpwnam(found.layout.controller_user).pw_uid == uid
                    and pwd.getpwnam(found.layout.agent_user).pw_uid == uid):
                return []
            return None
        # A process of another user is not an agent, so its view proves nothing.
        processes = [pid for pid in teams | supervisors if os.stat(Path(_PROC, str(pid))).st_uid == uid]
    except (KeyError, OSError):
        return None
    views = [read_mounts(pid) for pid in processes]
    return views if views and None not in views else None


def _mount_of(mounts: list[Mount], path: str) -> Mount | None:
    """The mount that holds the path. It goes down from the root, so a later mount hides what is under it."""
    ids = {mount.id for mount in mounts}
    held, below = None, [mount for mount in mounts if mount.parent not in ids or mount.parent == mount.id]
    while below := [mount for mount in below if Path(path).is_relative_to(mount.point)]:
        held = min(below, key=lambda mount: len(mount.point))
        below = [mount for mount in mounts if mount.parent == held.id and mount.id != held.id]
    return held


def _place(mounts: list[Mount], path: str) -> tuple[str, str] | None:
    """The disk and the place on it that a process with these mounts finds at the path."""
    held = _mount_of(mounts, path)
    if held is None:
        return None
    return held.device, os.path.normpath(os.path.join(held.root, os.path.relpath(path, held.point)))


def _proven(own: list[Mount] | None, parts: Sequence[str]) -> int:
    """How many of these steps from "/" lead to a mount point.

    The kernel writes its real path into the mount table. So none of them is a link, and a hung disk above the mount
    does not have to be asked.
    """
    held = _mount_of(own, os.path.join("/", *parts)) if own is not None and ".." not in parts else None
    return len(Path(held.point).parts) - 1 if held is not None else 0


def _resolve(path: Path, own: list[Mount] | None, touch: Callable[[str], None],
             *, follow_links: bool = True) -> tuple[str, list[str]]:
    """The real path, and the place of each symlink on the way to it. It calls `touch` before it asks for a step."""
    current, pending, links = "/", deque(path.absolute().parts[1:]), []
    while pending:
        if current == "/" and (known := _proven(own, pending)):
            current = os.path.join("/", *(pending.popleft() for _ in range(known)))
            continue
        part = pending.popleft()
        if part == "..":
            current = os.path.dirname(current)
            continue
        step = os.path.join(current, part)
        touch(step)
        if not stat.S_ISLNK(os.lstat(step).st_mode):
            current = step
            continue
        links.append(step)
        if not follow_links:
            return step, links
        if len(links) > 40:  # Linux pathname link traversal limit.
            raise OSError(errno.ELOOP, "Too many symbolic links", step)
        target = Path(os.readlink(step))
        if target.is_absolute():
            current = "/"
        pending.extendleft(reversed(target.parts[1:] if target.is_absolute() else target.parts))
    return current, links


def locate(folder: Folder, own: list[Mount] | None, views: list[list[Mount]] | None,
           ask: Callable[[str | None], None] = lambda device: None) -> FolderDisk | None:
    """The disk of one folder; None for an optional folder that does not exist. A hung disk blocks this call.

    `ask` gets the device before each step that touches it. It can wait, or raise to end the search.
    """
    def touch(step: str) -> None:
        held = _mount_of(own, step) if own is not None else None
        ask(held.device if held is not None else None)

    def unknown(reason: str) -> FolderDisk:
        return FolderDisk(folder.role, folder.path, None, None, reason)

    if folder.path is None:
        return unknown("no_path")
    try:
        path, links = _resolve(folder.path, own, touch, follow_links=folder.role != "added")
        if folder.role == "added" and links:
            return unknown("cannot_read")
        touch(path)
        mode = os.stat(folder.path).st_mode  # the kernel also refuses what the walk lets through, as ".." after a file
    except FileNotFoundError:
        return None if folder.optional else unknown("not_visible")
    except OSError:
        return unknown("not_visible")
    wanted = stat.S_ISREG if folder.role == "database" else stat.S_ISDIR
    held = _mount_of(own, path) if own is not None else None
    if held is None or not wanted(mode):
        return unknown("not_visible")
    if not views:
        return unknown("agents_view_unknown")
    # A private mount can hide a link on the way, so the agents must find each link and the target at the same place.
    if any(_place(view, step) != _place(own, step) for view in views for step in (*links, path)):
        return unknown("agents_see_differently")
    # A database file and a workspace are on the disk of their parent folder, unless they are mounted themselves.
    if folder.role in ("database", "workspace") and held.point != path:
        path = os.path.dirname(path)
    return FolderDisk(folder.role, Path(path), held.device, held.filesystem, None)


def disk_rows(found: Iterable[FolderDisk]) -> list[Disk]:
    """One row for each disk, and one for each unknown folder."""
    rows: dict[object, list[FolderDisk]] = {}
    for folder in dict.fromkeys(found):
        rows.setdefault(folder.device or (folder.role, folder.path), []).append(folder)
    return [Disk(members[0].device, members[0].filesystem, tuple(members),
                 any(folder.role == "data" for folder in members)) for members in rows.values()]
