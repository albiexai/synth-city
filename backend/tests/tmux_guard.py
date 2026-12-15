"""Refuse host tmux at the subprocess boundary of backend tests."""

import os
import shlex
import shutil
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest

_LAUNCHERS = frozenset({"tmux", "agent-tmux", "controller-tmux"})
_WRAPPERS = frozenset({"sudo", "runuser", "env", "timeout", "setsid", "nohup"})
_SHELLS = frozenset({"sh", "bash", "dash", "zsh"})
_MESSAGE = "Blocked host tmux in a backend test. Use a fake resolver or the private_tmux fixture."
_active = None


def _launcher(token: str) -> bool:
    path = Path(token)
    if path.is_absolute() and not os.path.lexists(path):
        # A deliberately missing executable should still report ENOENT.
        return False
    if path.name in _LAUNCHERS:
        return True
    return "/" in token and Path(os.path.realpath(path)).name in _LAUNCHERS


def _env_value(env, name, default=None):
    value = next((value for key, value in env.items() if os.fsdecode(key) == name), default)
    return None if value is None else os.fsdecode(value)


class TmuxGuard:
    def __init__(self, directory: Path):
        self.bin_dir = directory / "bin"
        self.log = directory / "blocked"
        self.private_commands = {}

    def install(self, monkeypatch):
        self.bin_dir.mkdir(parents=True)
        trap = self.bin_dir / "tmux"
        trap.write_text(f"#!/bin/sh\nprintf '%s\\n' tmux >> {shlex.quote(str(self.log))}\nexit 97\n")
        trap.chmod(0o700)
        for name in sorted(_LAUNCHERS - {"tmux"}):
            (self.bin_dir / name).symlink_to(trap)
        monkeypatch.setenv("PATH", str(self.bin_dir), prepend=os.pathsep)

        # A plain child process that reaches an ordinary system binary still
        # inherits a private default socket directory and no pane identity.
        sockets = self.bin_dir.parent / "sockets"
        sockets.mkdir(mode=0o700)
        monkeypatch.setenv("TMUX_TMPDIR", str(sockets))
        monkeypatch.delenv("TMUX", raising=False)
        monkeypatch.delenv("TMUX_PANE", raising=False)

    def refuse(self):
        with self.log.open("a") as output:
            output.write("tmux\n")
        raise RuntimeError(_MESSAGE)

    def shell(self, command, env):
        # The PATH trap handles normal shell lookup, even if the script ignores
        # its exit code. Refuse explicit executable paths before starting it.
        script = os.fsdecode(command)
        if "tmux" not in script:
            return
        lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        path = _env_value(env, "PATH", os.defpath)
        trap_first = path.split(os.pathsep, 1)[0] == str(self.bin_dir)
        for word in lexer:
            if _launcher(word) and ("/" in word or not trap_first):
                self.refuse()

    def check(self, executable, argv, env):
        command = os.fsdecode(executable)
        words = [os.fsdecode(arg) for arg in argv] if isinstance(argv, (list, tuple)) else [os.fsdecode(argv)]
        environment = os.environ if env is None else env

        name = Path(command).name
        if name in _SHELLS and "-c" in words:
            position = words.index("-c") + 1
            if position < len(words):
                self.shell(words[position], environment)
            return
        if name in _WRAPPERS and any(_launcher(word) for word in words[1:]):
            self.refuse()
        if not _launcher(command):
            return
        for prefix, socket_dir in self.private_commands.items():
            first_argument = len(prefix)
            if (tuple(words[:first_argument]) == prefix and command == prefix[0]
                    and len(words) > first_argument and not words[first_argument].startswith("-")
                    and _env_value(environment, "TMUX_TMPDIR") == socket_dir
                    and _env_value(environment, "TMUX") is None
                    and _env_value(environment, "TMUX_PANE") is None):
                return
        self.refuse()


def _audit(event, args):
    guard = _active
    if guard is None:
        return
    if event == "subprocess.Popen":
        executable, argv, _cwd, env = args
        guard.check(executable, argv, env)
    elif event in {"os.exec", "os.posix_spawn"}:
        executable, argv, env = args
        guard.check(executable, argv, env)
    elif event == "os.system":
        guard.shell(args[0], os.environ)


sys.addaudithook(_audit)


@pytest.fixture(autouse=True)
def isolate_host_tmux(tmp_path, monkeypatch):
    global _active
    guard = TmuxGuard(tmp_path / "host-tmux-guard")
    guard.install(monkeypatch)
    _active = guard
    try:
        yield guard
    finally:
        _active = None
        if guard.log.exists():
            pytest.fail(_MESSAGE, pytrace=False)


@pytest.fixture
def private_tmux(isolate_host_tmux):
    """Provide system tmux only with an explicit, per-test private server name."""
    binary = shutil.which("tmux", path=os.defpath)
    if binary is None:
        pytest.skip("The system tmux executable is required for a private server")
    with tempfile.TemporaryDirectory(prefix="sc-tmux-", dir="/tmp") as sockets:
        def command(name):
            prefix = (binary, "-f", "/dev/null", "-L", f"fixture-{uuid4().hex[:12]}-{name}")
            isolate_host_tmux.private_commands[prefix] = sockets
            return prefix

        def environment(base=None):
            data = dict(os.environ if base is None else base)
            data.pop("TMUX", None)
            data.pop("TMUX_PANE", None)
            data["TMUX_TMPDIR"] = sockets
            return data

        yield command, environment
