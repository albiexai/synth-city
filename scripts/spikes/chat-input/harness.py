"""A private tmux server that watches how a terminal program takes pasted text."""

import os
import pwd
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
import time
import unicodedata
from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ESCAPE = re.compile(r"\x1b\[[0-9;:?]*[ -/]*[@-~]|\x1b[()][0-9A-B]|[\x0e\x0f]")
_PRIVATE = (
    r"\w+://\S+",
    r"[\w.+-]+@[\w-]+\.[\w.-]+",
    r"(?<!\w)(?:~/[^\s│]+|(?:/[\w.@+%-]+){2,}/?)",
)
_PASTE_MODE = re.compile(rb"\x1b\[\?([\d;]*)([hl])")
# The program waits until its output is recorded, so the first mode change is not lost.
_GATE = 'while [ ! -e "$0" ]; do sleep 0.05; done; exec "$@"'
_BUFFER = "spike-text"


class Refused(RuntimeError):
    """The harness cannot run safely here."""


def system_tmux() -> str:
    """The real tmux binary. A launcher script can send every command to a shared server."""
    found = shutil.which("tmux")
    if found is None:
        raise Refused("tmux is not on PATH")
    path = os.path.realpath(found)
    with open(path, "rb") as binary:
        if binary.read(4) != b"\x7fELF":
            raise Refused("The tmux on PATH is not the tmux binary. Put the folder of the real one first on PATH")
    return path


def _columns(character: str) -> int:
    if unicodedata.combining(character):
        return 0
    return 2 if unicodedata.east_asian_width(character) in "WF" else 1


class Mask:
    """Replace names and paths with `x`, and keep the width of each line and its colours."""

    def __init__(self, names: Sequence[str]) -> None:
        words = [re.escape(name) for name in sorted(names, key=len, reverse=True) if name.strip()]
        self._patterns = [re.compile(pattern, re.IGNORECASE) for pattern in (*words, *_PRIVATE)]

    def __call__(self, screen: str, width: int) -> str:
        # A link target is not visible, but it is in the capture.
        screen = _OSC.sub("", screen)
        colours = {i for match in _ESCAPE.finditer(screen) for i in range(*match.span())}
        shown, column = [], 0
        for index, character in enumerate(screen):
            if index in colours:
                continue
            if character == "\n":
                wrapped, column = column >= width, 0
                if wrapped:
                    continue
            else:
                column += _columns(character)
            shown.append(index)
        text = "".join(screen[index] for index in shown)
        result = list(screen)
        for pattern in self._patterns:
            for match in pattern.finditer(text):
                for index in shown[match.start():match.end()]:
                    result[index] = "x" * _columns(screen[index])
        return "".join(result)


def local_names() -> list[str]:
    account = pwd.getpwuid(os.getuid())
    return [account.pw_name, account.pw_gecos.split(",")[0], account.pw_dir, socket.gethostname()]


class Pane:
    def __init__(self, server: "Server", pane_id: str, stream: Path, mask: Mask) -> None:
        self._server, self.id, self._stream, self._mask = server, pane_id, stream, mask
        self.repo = server.repo

    def ask(self, format_: str) -> str:
        return self._server.tmux("display-message", "-p", "-t", self.id, format_).strip()

    def capture(self, colours: bool = False) -> str:
        """The screen without names and paths. Nothing else returns screen text."""
        width = int(self.ask("#{pane_width}"))
        options = ["-p", "-e"] if colours else ["-p"]
        return self._mask(self._server.tmux("capture-pane", *options, "-t", self.id), width)

    def paste(self, text: bytes, bracketed: bool) -> None:
        self._server.tmux("load-buffer", "-b", _BUFFER, "-", stdin=text)
        form = ["-d", "-r", "-p"] if bracketed else ["-d", "-r"]
        self._server.tmux("paste-buffer", *form, "-b", _BUFFER, "-t", self.id)

    def keys(self, *names: str) -> None:
        if names:
            self._server.tmux("send-keys", "-t", self.id, *names)

    def resize(self, width: int, height: int) -> None:
        self._server.tmux("resize-window", "-t", self.id, "-x", str(width), "-y", str(height))

    def paste_mode_signs(self) -> dict[str, bool | None]:
        """What each candidate says about bracketed paste now. None means that it does not know."""
        last = None
        for modes, switch in _PASTE_MODE.findall(self._stream.read_bytes()):
            if b"2004" in modes.split(b";"):
                last = switch == b"h"
        flag = {"1": True, "0": False}.get(self.ask("#{bracket_paste_flag}"))
        if self.ask("#{pane_dead}") == "1":
            last = flag = None
        return {"output_stream": last, "bracket_paste_flag": flag}

    def settle(self, since: str | None = None, limit: float = 3) -> tuple[str, float | None]:
        """Read until two reads, 200 ms apart, are equal and differ from `since`. None means never."""
        start = time.monotonic()
        previous = self.capture()
        while time.monotonic() - start < limit:
            time.sleep(0.2)
            screen = self.capture()
            if screen == previous and screen != since:
                return screen, round(time.monotonic() - start, 2)
            previous = screen
        return previous, None

    def wait_for(self, pattern: str, limit: float = 30) -> None:
        deadline = time.monotonic() + limit
        while not re.search(pattern, self.capture()):
            if time.monotonic() > deadline:
                raise TimeoutError(f"The screen never showed {pattern!r}")
            time.sleep(0.05)

    def close(self) -> None:
        self._server.run("kill-session", "-t", self.id)


class Server:
    """One tmux server with its own name, socket folder, HOME and throwaway repository."""

    def __init__(self) -> None:
        self.binary = system_tmux()
        self._directory = tempfile.TemporaryDirectory(prefix="spike-chat-", dir="/tmp")
        self.root = Path(self._directory.name).resolve()
        self.name = f"spike-{uuid4().hex}"
        self.socket = self.root / f"tmux-{os.getuid()}" / self.name
        self.repo = self.root / "repo"
        home = self.root / "home"
        home.mkdir()
        self.env = {
            "HOME": str(home), "LC_ALL": "C.UTF-8", "PATH": os.defpath, "SHELL": "/bin/sh",
            "TERM": "xterm-256color", "TMUX_TMPDIR": str(self.root),
        }
        try:
            subprocess.run(["git", "init", "-q", str(self.repo)], env=self.env, check=True, timeout=10)
            # Ask for the socket before anything is created on the server.
            used = self.tmux("start-server", ";", "display-message", "-p", "#{socket_path}").strip()
            if used != str(self.socket):
                raise Refused("tmux used a socket outside the private folder")
        except BaseException:
            self._directory.cleanup()
            raise

    def __enter__(self) -> "Server":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        try:
            self.kill()
        finally:
            self._directory.cleanup()

    def kill(self) -> None:
        self.run("kill-server")

    def run(self, *args: str, stdin: bytes = b"") -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [self.binary, "-L", self.name, "-f", "/dev/null", *args],
            cwd=self.root, env=self.env, input=stdin, capture_output=True, timeout=5,
        )

    def tmux(self, *args: str, stdin: bytes = b"") -> str:
        result = self.run(*args, stdin=stdin)
        if result.returncode:
            raise RuntimeError(f"tmux {args[0]} failed")
        return result.stdout.decode(errors="replace")

    def start(self, argv: Sequence[str], names: Sequence[str] = (), size: tuple[int, int] = (120, 40)) -> Pane:
        """Start a program in the throwaway repository and record its output from the first byte."""
        run = uuid4().hex
        gate, stream = self.root / f"{run}.gate", self.root / f"{run}.stream"
        stream.touch()
        pane_id = self.tmux(
            "new-session", "-d", "-P", "-F", "#{pane_id}", "-x", str(size[0]), "-y", str(size[1]),
            "-c", str(self.repo), "/bin/sh", "-c", _GATE, str(gate), *argv,
        ).strip()
        self.tmux("set-option", "-w", "-t", pane_id, "remain-on-exit", "on")
        self.tmux("pipe-pane", "-O", "-t", pane_id, f"exec cat > {shlex.quote(str(stream))}")
        gate.touch()
        return Pane(self, pane_id, stream, Mask([*local_names(), str(self.root), *names]))
