"""Refuse host tmux at the subprocess boundary of backend tests."""

import os
import shlex
import shutil
import sys
import tempfile
from contextlib import ExitStack, contextmanager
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


def _shell_script(arguments):
    options = iter(arguments)
    command_mode = False
    login = False
    for arg in options:
        if arg in {"-", "--"}:
            return (next(options, None) if command_mode else None), login
        if len(arg) < 2 or arg[0] not in "-+":
            return (arg if command_mode else None), login
        if arg.startswith("--"):
            if arg == "--login":
                login = True
            if arg in {"--init-file", "--rcfile"}:
                next(options, None)
            continue
        for flag in arg[1:]:
            if flag in {"o", "O"}:
                next(options, None)
        if arg[0] == "-":
            login = login or "l" in arg[1:]
            command_mode = command_mode or "c" in arg[1:]
    return None, login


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

    def shell(self, command, env, *, login=False):
        # The PATH trap handles normal shell lookup, even if the script ignores
        # its exit code. Refuse explicit executable paths before starting it.
        script = os.fsdecode(command)
        if "tmux" not in script:
            return
        lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        path = _env_value(env, "PATH", os.defpath)
        # A login shell can replace the inherited PATH before running the command.
        trap_first = not login and path.split(os.pathsep, 1)[0] == str(self.bin_dir)
        for word in lexer:
            if _launcher(word) and ("/" in word or not trap_first):
                self.refuse()

    def check(self, executable, argv, env):
        command = os.fsdecode(executable)
        words = [os.fsdecode(arg) for arg in argv] if isinstance(argv, (list, tuple)) else [os.fsdecode(argv)]
        environment = os.environ if env is None else env

        name = Path(command).name
        if name in _SHELLS:
            script, login = _shell_script(words[1:])
            if script is not None:
                self.shell(script, environment, login=login)
        if name in _WRAPPERS and any(_launcher(word) for word in words[1:]):
            self.refuse()
        if not _launcher(command):
            return
        for prefix, socket_dir in self.private_commands.items():
            first_argument = len(prefix)
            # Of tmux's own options only -D, alone: a private server in the foreground (#3570).
            foreground = words[first_argument:] == ["-D"]
            # And -C, only to attach: a client in control mode (#3562). The socket stays the private one.
            control = words[first_argument:first_argument + 2] == ["-C", "attach-session"]
            if (tuple(words[:first_argument]) == prefix and command == prefix[0]
                    and len(words) > first_argument and (foreground or control or not words[first_argument].startswith("-"))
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


@contextmanager
def _activate(guard, monkeypatch):
    global _active
    previous = _active
    guard.install(monkeypatch)
    _active = guard
    try:
        yield guard
    finally:
        _active = previous


_suite_guard = pytest.StashKey[TmuxGuard]()


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    stack = ExitStack()
    config.add_cleanup(stack.close)
    directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="sc-tmux-guard-"))
    monkeypatch = stack.enter_context(pytest.MonkeyPatch.context())
    config.stash[_suite_guard] = stack.enter_context(_activate(TmuxGuard(Path(directory)), monkeypatch))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_sessionfinish(session):
    result = yield
    guard = session.config.stash[_suite_guard]
    if guard.log.exists() or any(guard.bin_dir.parent.glob("case-*/blocked")):
        print(f"\n{_MESSAGE}")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    return result


@pytest.fixture(autouse=True)
def isolate_host_tmux(request, monkeypatch):
    suite = request.config.stash[_suite_guard]
    # A fixture can hold a child's PATH until session teardown. Its trap and
    # log have to outlive the individual test and pytest's temporary directories.
    directory = tempfile.mkdtemp(prefix="case-", dir=suite.bin_dir.parent)
    guard = TmuxGuard(Path(directory))
    with _activate(guard, monkeypatch):
        yield guard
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
