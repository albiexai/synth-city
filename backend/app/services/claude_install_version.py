"""The version of the Claude Code that an agent launch starts, read without running anything as the agent user.

A launch runs plain `claude`, so the pane's PATH decides which copy starts (#2705). The controller proves that PATH
only from the shipped tmux wrapper pair, which it reads and never runs or imports:

* the controller's `tmux` is `exec /usr/bin/sudo -n -u <agent user> <wrapper> "$@"` and nothing else;
* the wrapper is the shipped `scripts/product-factory/agent-tmux` with, at most, other string literals. Its
  `sanitized_env` sets the PATH.

The first executable `claude` on that PATH is the launched one. Its version comes from disk (the native installer's
`versions/<version>` file name, or the npm package's `package.json`, #1069), or from the controller's own `--version`
when it is the same native file. Anything that cannot be proven is unknown. It is never the version of another copy.
No `claude --version` and no `sudo` runs here.
"""
from __future__ import annotations

import ast
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

UNKNOWN = "version unknown (cannot read the agent user's install)"
UNPROVEN = "version unknown (cannot determine which Claude Code a launch starts)"
# A plain semantic version, optionally with a pre-release or build suffix. Never a path, never free text.
_VERSION = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
_PACKAGE_FILE_LIMIT = 1_048_576
_SCRIPT_LIMIT = 262_144
_HOME_PREFIXES = (".npm-global", ".local")     # where the agent user's own copies live
_SHIPPED_WRAPPER = Path(__file__).resolve().parents[3] / "scripts" / "product-factory" / "agent-tmux"
_TMUX_COMMAND = re.compile(r'exec /usr/bin/sudo -n -u ([a-z_][a-z0-9_-]*) (/[A-Za-z0-9_./-]+) "\$@"')


@dataclass(frozen=True)
class LaunchedClaude:
    path: str | None        # the file a launch starts, when the launch PATH is proven
    version: str | None
    source: str | None      # "native", "npm" or "controller" when the version is known
    reason: str | None      # UNPROVEN or UNKNOWN when it is not
    note: str | None        # a different copy in the agent user's home


def _is_version(value: object) -> bool:
    return isinstance(value, str) and bool(_VERSION.match(value))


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


def _read_script(path: Path) -> str:
    info = os.stat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_size > _SCRIPT_LIMIT:      # never wait on a FIFO or read a program
        raise ValueError("not a script")
    return path.read_text(encoding="utf-8")


def _shape(source: str) -> str:
    """The wrapper's code with every string literal blanked: paths and user names may differ, the code may not."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            node.value = ""
    return ast.dump(tree)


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


def _first_claude(path: str) -> Path | None:
    """The `claude` a PATH search starts. An entry that cannot be judged raises OSError: a later copy proves nothing."""
    for entry in path.split(":"):
        if not os.path.isabs(entry):             # depends on the pane's working folder
            raise OSError("relative PATH entry")
        candidate = Path(entry) / "claude"
        try:
            mode = os.stat(candidate).st_mode
        except (FileNotFoundError, NotADirectoryError):
            continue
        if stat.S_ISREG(mode) and mode & 0o111:
            return candidate
    return None


def _disk_version(launcher: Path) -> tuple[str | None, str | None]:
    """(version, source) from what is on disk, or (None, None)."""
    try:
        target = launcher.resolve(strict=True)
        if target.parent.name == "versions" and target.parent.parent.name == "claude" and _is_version(target.name):
            return target.name, "native"
        version = _npm(launcher)
    except (OSError, ValueError, RuntimeError):
        return None, None
    return version, "npm" if version else None


def _is_the_controllers(launched: Path, controller_binary: str | None) -> bool:
    """True for the same native file. A script may start another program for another user."""
    if not controller_binary:
        return False
    try:
        if not os.path.samefile(launched, controller_binary):
            return False
        with launched.open("rb") as stream:
            return stream.read(2) != b"#!"
    except OSError:
        return False


def _other_copies(home: Path, launched: Path) -> str | None:
    found = []
    for prefix in _HOME_PREFIXES:
        copy = home / prefix / "bin" / "claude"
        try:
            mode = os.stat(copy).st_mode
            if not stat.S_ISREG(mode) or not mode & 0o111 or os.path.samefile(copy, launched):
                continue
        except OSError:                          # absent or unreadable: nothing to claim
            continue
        found.append(f"{copy} (version {_disk_version(copy)[0] or 'unknown'})")
    if not found:
        return None
    return f"The agent user's home has a different Claude Code: {', '.join(found)}. A launch does not start it."


def read_launched_claude(home: Path, agent_user: str, tmux: str | None, controller_binary: str | None,
                         controller_version: str | None) -> LaunchedClaude:
    """The Claude Code an agent launch starts, or unknown. It never raises and never executes."""
    path = agent_launch_path(tmux, agent_user) if tmux else None
    if path is None:
        return LaunchedClaude(None, None, None, UNPROVEN, None)
    try:
        launched = _first_claude(path)
    except OSError:
        launched = None
    if launched is None:
        return LaunchedClaude(None, None, None, UNKNOWN, None)
    version, source = _disk_version(launched)
    if version is None and _is_version(controller_version) and _is_the_controllers(launched, controller_binary):
        version, source = controller_version, "controller"
    return LaunchedClaude(str(launched), version, source, None if version else UNKNOWN, _other_copies(home, launched))
