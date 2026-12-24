"""The Claude Code version of another user's install, read from disk and never by running anything (#1069).

The controller must show the agent user's version, not its own. Nothing here runs a program: no `claude --version`,
no `sudo`, no execution as the agent user. The version is read only through the ACTIVE launcher, because an install
folder or a package that merely exists does not say which binary runs:

* the native installer: `~/.local/bin/claude` is a symlink to `.../claude/versions/<version>`; the target's name is the
  version;
* an npm install under the user's own prefix: `<prefix>/bin/claude` is a symlink into a
  `node_modules/@anthropic-ai/claude-code` package, and that package's `package.json` names the version.

Anything else (no launcher, a launcher that is not a symlink, a dangling or unexpected target, a file that cannot be
read, a value that is not a plain semantic version) is unknown. Unknown is the safe answer.

The paths come from the scoped user's home and from symlinks on that user's disk, never from a request.

`proven_launch` proves the PATH of an agent pane (#2705). It reads the shipped tmux wrapper pair and never runs or
imports it:

* the controller's `tmux` is `exec /usr/bin/sudo -n -u <agent user> <wrapper> "$@"` and nothing else;
* the wrapper is the shipped `scripts/product-factory/agent-tmux`; only the installation's own values differ;
* neither file has a CR byte or a coding declaration, which change what the kernel or Python reads;
* the agent user's shell reads no startup file for a command, so it keeps that PATH;
* no tmux configuration file exists for the agent user, because one can set another shell.

Anything else is unproven. `agent_can_run` says whether the agent user can execute a file. The status pages use
neither yet (#2876).
"""
from __future__ import annotations

import ast
import json
import os
import pwd
import re
import stat
from collections import deque
from dataclasses import dataclass
from pathlib import Path

UNKNOWN = "version unknown (cannot read the agent user's install)"
# A plain semantic version, optionally with a pre-release or build suffix. Never a path, never free text.
_VERSION = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
_PACKAGE_FILE_LIMIT = 1_048_576
_NPM_PREFIXES = (".npm-global", ".local")
_SCRIPT_LIMIT = 262_144
_SHIPPED_WRAPPER = Path(__file__).resolve().parents[3] / "scripts" / "product-factory" / "agent-tmux"
_INSTALL_CONSTANTS = {"LIVE_SOCKET", "_LEGACY_LIVE_SOCKET", "_TOOLS_DIR"}     # values that an installation sets
_INSTALL_ENVIRONMENT = {"PATH", "LANG", "SYNTH_CITY_URL", "SYNTH_CITY_PROVIDER"}
_PLAIN_SHELLS = {f"{folder}/{name}" for folder in ("/bin", "/usr/bin")     # no startup file for `-c`, unlike zsh or fish
                 for name in ("sh", "dash", "bash")}
_CODING = re.compile(rb"^[ \t\f]*#.*?coding[:=]")                              # Python reads it on line 1 or 2 (PEP 263)
_ACCESS_LISTS = {"system.posix_acl_access", "system.nfs4_acl", "system.richacl"}
_SYSTEM_TMUX_CONFIG = Path("/etc/tmux.conf")
_HOME_TMUX_CONFIGS = (".tmux.conf", ".config/tmux/tmux.conf")
_TMUX_COMMAND = re.compile(r'exec /usr/bin/sudo -n -u ([a-z_][a-z0-9_-]*) (/[A-Za-z0-9_./-]+) "\$@"')


@dataclass(frozen=True)
class InstalledVersion:
    version: str | None
    source: str | None  # "native" or "npm" when the version is known


def _is_version(value: object) -> bool:
    return isinstance(value, str) and bool(_VERSION.match(value))


def _native(launcher: Path) -> str | None:
    """The version named by a native-installer launcher, or None when the launcher is not one."""
    target = Path(os.readlink(launcher))
    if target.parent.name != "versions" or target.parent.parent.name != "claude" or not _is_version(target.name):
        return None
    return target.name if os.path.exists(launcher) else None      # a dangling link is not the active binary


def _npm(launcher: Path) -> str | None:
    """The version of the npm package a launcher resolves into, or None."""
    resolved = launcher.resolve(strict=True)
    for root in (resolved, *resolved.parents):
        if root.name == "claude-code" and root.parent.name == "@anthropic-ai" and root.parent.parent.name == "node_modules":
            package = root / "package.json"
            if package.stat().st_size > _PACKAGE_FILE_LIMIT:
                return None
            metadata = json.loads(package.read_text(encoding="utf-8"))
            if not isinstance(metadata, dict):          # valid JSON that is not an object (a list, a number, null) names nothing
                return None
            version = metadata.get("version")
            return version if _is_version(version) else None
    return None


def read_installed_version(home: Path) -> InstalledVersion:
    """The Claude Code version the user at `home` actually launches, or unknown. It never raises and never executes.

    Every supported launcher that is a live symlink is read. Two launchers do not say which one runs, so the version is
    known only when all of them agree; a launcher whose version cannot be read, or two that disagree, is unknown.
    A path that is not a symlink (a wrapper script, nothing at all) is not a launcher and is passed over.
    """
    unknown = InstalledVersion(None, None)
    found: list[InstalledVersion] = []
    try:
        for prefix in _NPM_PREFIXES:
            launcher = home / prefix / "bin" / "claude"
            if not launcher.is_symlink():
                continue
            native = _native(launcher)
            if native is not None:
                found.append(InstalledVersion(native, "native"))
                continue
            npm = _npm(launcher)
            if npm is None:
                return unknown
            found.append(InstalledVersion(npm, "npm"))
    except (OSError, ValueError, RuntimeError):
        return unknown
    if len({installed.version for installed in found}) != 1:
        return unknown
    return found[0]


def _read_script(path: Path) -> str:
    info = os.stat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_size > _SCRIPT_LIMIT:      # never wait on a FIFO or read a program
        raise ValueError("not a script")
    data = path.read_bytes()
    if b"\r" in data or any(_CODING.match(line) for line in data.split(b"\n", 2)[:2]):
        raise ValueError("not the text that runs")
    return data.decode("utf-8")


def _shape(source: str) -> tuple[str, str]:
    """The wrapper's `#!` line and code. Only the installation's own values and the docstrings are blanked."""
    tree = ast.parse(source)
    own: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) in _INSTALL_CONSTANTS for t in node.targets):
            own.append(node.value)
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "getpwnam":
            own.extend(node.args)
        elif isinstance(node, ast.Dict):
            own.extend(value for key, value in zip(node.keys, node.values)
                       if isinstance(key, ast.Constant) and key.value in _INSTALL_ENVIRONMENT)
        elif isinstance(node, (ast.Module, ast.FunctionDef)) and ast.get_docstring(node) is not None:
            own.append(node.body[0])
    for part in own:
        for node in ast.walk(part):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                node.value = ""
    return source.partition("\n")[0], ast.dump(tree)


def agent_launch_path(tmux: str, agent_user: str) -> str | None:
    """The PATH of a pane that `tmux` starts for `agent_user`, or None when the shipped wrapper pair does not prove it."""
    try:
        shebang, *lines = [line.strip() for line in _read_script(Path(tmux)).splitlines()]
        commands = [line for line in lines if line and not line.startswith("#")]
        match = _TMUX_COMMAND.fullmatch(commands[0]) if shebang == "#!/bin/sh" and len(commands) == 1 else None
        if match is None or match[1] != agent_user:
            return None
        source = _read_script(Path(match[2]))
        if _shape(source) != _shape(_read_script(_SHIPPED_WRAPPER)):
            return None
        # From here the structure is the shipped one; only the literals are the installation's.
        tree = ast.parse(source)
        constants = {target.id: node.value.value for node in tree.body
                     if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
                     for target in node.targets if isinstance(target, ast.Name)}
        environment = next(node for node in tree.body
                           if isinstance(node, ast.FunctionDef) and node.name == "sanitized_env")
        user_lookup, returned = environment.body
        if user_lookup.value.args[0].value != agent_user:
            return None
        value = next(v for k, v in zip(returned.value.keys, returned.value.values) if k.value == "PATH")
        parts = value.values if isinstance(value, ast.JoinedStr) else [value]
        return "".join(part.value if isinstance(part, ast.Constant) else constants[part.value.id] for part in parts)
    except (OSError, ValueError, SyntaxError, RecursionError, LookupError, AttributeError, TypeError, StopIteration):
        return None


def _has_no_tmux_config(home: Path) -> bool:
    """True only when each place that the agent user's tmux reads is certainly empty."""
    for file in (_SYSTEM_TMUX_CONFIG, *(home / name for name in _HOME_TMUX_CONFIGS)):
        try:
            os.stat(file)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return False
        return False
    return True


def proven_launch(tmux: str | None, agent_user: str) -> tuple[str, pwd.struct_passwd] | None:
    """The PATH of an agent pane and the agent's account, or None when a part is unproven. It never raises."""
    path = agent_launch_path(tmux, agent_user) if tmux else None
    try:
        agent = pwd.getpwnam(agent_user)
    except KeyError:
        return None
    if path is None or agent.pw_shell not in _PLAIN_SHELLS or not _has_no_tmux_config(Path(agent.pw_dir)):
        return None
    return path, agent


def agent_can_run(path: Path, agent: pwd.struct_passwd) -> bool | None:
    """Whether the agent user can execute the file at this absolute path. None when mode bits cannot settle it.

    It judges each folder that the path searches, also through links, and then the file and its mount. An access control
    list, or anything that the controller cannot read, gives None. A missing file is False: a PATH search passes over it.
    """
    if agent.pw_uid == 0:                      # mode bits do not limit root
        return None
    try:
        groups = set(os.getgrouplist(agent.pw_name, agent.pw_gid))

        def allows(entry: Path, info: os.stat_result) -> bool | None:
            if _ACCESS_LISTS.intersection(os.listxattr(entry)):
                return None
            if info.st_uid == agent.pw_uid:
                return bool(info.st_mode & stat.S_IXUSR)
            return bool(info.st_mode & (stat.S_IXGRP if info.st_gid in groups else stat.S_IXOTH))

        current, pending, links = Path(path.anchor), deque(path.parts[1:]), 0
        while pending:
            info = os.stat(current)
            if not stat.S_ISDIR(info.st_mode):
                return False
            if (searched := allows(current, info)) is not True:
                return searched
            part = pending.popleft()
            if part in ("", "."):              # from "//", "/." or a final "/" in a link
                continue
            if part == "..":
                current = current.parent
            elif stat.S_ISLNK(os.lstat(current / part).st_mode):
                if (links := links + 1) > 40:  # the kernel's limit
                    return None
                target = os.readlink(current / part)
                if target.startswith("/"):
                    current = Path("/")
                pending.extendleft(reversed(target.split("/")))     # Path would drop a final "/"
            else:
                current = current / part
        info = os.stat(current)
        if not stat.S_ISREG(info.st_mode) or os.statvfs(current).f_flag & os.ST_NOEXEC:
            return False
        return allows(current, info)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, AttributeError):          # AttributeError: a system without extended attributes
        return None
