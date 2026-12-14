"""Candidate A (throwaway): watch and type into one tmux pane without a tmux client.

Output: ``pipe-pane -O`` streams the pane's output into a FIFO, after a
``capture-pane -e`` snapshot of the visible screen.
Input: the client's bytes are parsed into printable text (sent with
``send-keys -H``, one hex byte per argument, so no text is ever parsed by tmux)
and a fixed allowlist of key names. Everything else is dropped.
Every write runs inside one ``if-shell -F`` in the server, which re-checks the
pane's PID and that the pane is not in a mode, so the check and the send are a
single server-side step.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

TMUX = "/usr/bin/tmux"

# Escape sequences an xterm-like client sends for allowlisted keys.
SEQUENCES: dict[bytes, str] = {
    b"\x1b[A": "Up", b"\x1b[B": "Down", b"\x1b[C": "Right", b"\x1b[D": "Left",
    b"\x1bOA": "Up", b"\x1bOB": "Down", b"\x1bOC": "Right", b"\x1bOD": "Left",
    b"\x1b[H": "Home", b"\x1b[F": "End", b"\x1bOH": "Home", b"\x1bOF": "End",
    b"\x1b[1~": "Home", b"\x1b[4~": "End",
    b"\x1b[5~": "PPage", b"\x1b[6~": "NPage",
    b"\x1b[3~": "DC",     # Delete: addition to the plan's list
    b"\x1b[Z": "BTab",    # Shift-Tab (Claude Code's mode switch): addition
}
SINGLE: dict[int, str] = {0x0D: "Enter", 0x09: "Tab", 0x7F: "BSpace"}
ALLOWED_KEYS = frozenset(
    {"Enter", "Tab", "BSpace", "Escape", *SEQUENCES.values()}
    | {f"C-{chr(c)}" for c in range(ord("a"), ord("z") + 1)}
)
# Max bytes of text per tmux invocation: a client command must fit in one
# 16 KiB tmux message, and each byte costs three characters ("61 ").
CHUNK_BYTES = 3000


class Refused(Exception):
    pass


def _skip_string(data: bytes, i: int) -> int:
    """Index after an OSC/DCS/SOS/PM/APC string starting at data[i] (ESC).
    Only OSC may end with BEL; the others end only at ST (ESC \\), so a BEL
    nested inside a DCS passthrough does not end it early."""
    osc = data[i + 1] == 0x5D
    j = i + 2
    while j < len(data):
        if osc and data[j] == 0x07:
            return j + 1
        if data[j] == 0x1B and j + 1 < len(data) and data[j + 1] == 0x5C:
            return j + 2
        j += 1
    return len(data)


def translate(data: bytes) -> list[tuple[str, object]]:
    """Client bytes -> [("text", bytes) | ("key", name)]; anything else is dropped."""
    out: list[tuple[str, object]] = []
    text = bytearray()

    def key(name: str) -> None:
        if text:
            out.append(("text", bytes(text)))
            text.clear()
        assert name in ALLOWED_KEYS, name
        out.append(("key", name))

    i, n = 0, len(data)
    while i < n:
        b = data[i]
        if b == 0x1B:
            for seq, name in SEQUENCES.items():
                if data.startswith(seq, i):
                    key(name)
                    i += len(seq)
                    break
            else:
                nxt = data[i + 1] if i + 1 < n else None
                if data.startswith(b"\x1b[M", i):  # X10 mouse: CSI M + 3 raw bytes
                    i += 6
                elif nxt == 0x5B:  # CSI: drop through the final byte
                    j = i + 2
                    while j < n and not (0x40 <= data[j] <= 0x7E):
                        j += 1
                    i = j + 1
                elif nxt in (0x5D, 0x50, 0x58, 0x5E, 0x5F):  # OSC DCS SOS PM APC
                    i = _skip_string(data, i)
                elif nxt == 0x4F:  # unknown SS3
                    i += 3
                else:
                    key("Escape")
                    i += 1
            continue
        if b in SINGLE:
            key(SINGLE[b])
            i += 1
            continue
        if 0x01 <= b <= 0x1A:
            key(f"C-{chr(b + 96)}")
            i += 1
            continue
        if b < 0x20:
            i += 1  # NUL, C-\ C-] C-^ C-_: dropped
            continue
        # One UTF-8 character, strictly decoded; C0/C1 controls dropped.
        length = 1 if b < 0x80 else 2 if b >> 5 == 0b110 else 3 if b >> 4 == 0b1110 else 4 if b >> 3 == 0b11110 else 0
        chunk = data[i:i + length] if length else b""
        try:
            ch = chunk.decode("utf-8") if chunk else ""
        except UnicodeDecodeError:
            ch = ""
        if len(ch) == 1 and unicodedata.category(ch) != "Cc":
            text += chunk
            i += length
        else:
            i += 1
    if text:
        out.append(("text", bytes(text)))
    return out


def _start_time(pid: int) -> str:
    stat = Path(f"/proc/{pid}/stat").read_text()
    return stat[stat.rindex(")") + 2:].split()[19]  # field 22: starttime


@dataclass
class Relay:
    socket_path: str
    pane_id: str
    pane_pid: int
    pane_start: str
    fifo: Path
    fd: int
    env: dict = field(repr=False, default_factory=dict)
    guard: bool = True  # False only for the negative control in run_checks

    def _tmux(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([TMUX, "-S", self.socket_path, *args], env=self.env,
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=60)

    # -- output --------------------------------------------------------------
    def snapshot(self) -> bytes:
        """The visible screen, as bytes that redraw it on an empty terminal."""
        f = self._tmux("display-message", "-p", "-t", self.pane_id,
                       "#{alternate_on} #{cursor_x} #{cursor_y} #{cursor_flag}").stdout.split()
        alt, cx, cy, visible = (int(v) for v in f)
        lines = self._tmux("capture-pane", "-p", "-e", "-N", "-t", self.pane_id).stdout.rstrip(b"\n").split(b"\n")
        out = b"\x1b[?1049h" if alt else b""
        # capture-pane -e carries attributes across line ends: do not reset between lines.
        out += b"\x1b[0m\x1b[H\x1b[2J" + b"\r\n".join(lines) + b"\x1b[0m"
        out += f"\x1b[{cy + 1};{cx + 1}H".encode() + (b"" if visible else b"\x1b[?25l")
        return out

    def read(self) -> bytes:
        try:
            return os.read(self.fd, 65536)
        except BlockingIOError:
            return b""

    # -- input ---------------------------------------------------------------
    def _check_identity(self) -> None:
        try:
            if _start_time(self.pane_pid) != self.pane_start:
                raise Refused("pane process start time changed")
        except (FileNotFoundError, ProcessLookupError):
            raise Refused("pane process is gone")

    def _send(self, commands: list[str]) -> None:
        body = " ; ".join(commands)
        if self.guard:
            cond = (f"#{{&&:#{{==:#{{pane_pid}},{self.pane_pid}}},"
                    f"#{{&&:#{{==:#{{pane_in_mode}},0}},#{{==:#{{pane_dead}},0}}}}}}")
            r = self._tmux("if-shell", "-F", "-t", self.pane_id, cond, body, "display-message -p REFUSED")
        else:
            r = self._tmux(*_split_cmds(commands))
        if r.returncode != 0:
            raise Refused(r.stderr.decode(errors="replace").strip() or "tmux failed")
        if b"REFUSED" in r.stdout:
            raise Refused("pane identity or mode check failed in the server")

    def write(self, data: bytes) -> None:
        if self.guard:
            self._check_identity()
        commands: list[str] = []
        size = 0
        for kind, value in translate(data):
            if kind == "key":
                commands.append(f"send-keys -t {self.pane_id} {value}")
                size += 1
            else:
                raw = value  # type: ignore[assignment]
                for k in range(0, len(raw), CHUNK_BYTES):
                    part = raw[k:k + CHUNK_BYTES]
                    if commands and size + len(part) > CHUNK_BYTES:
                        self._send(commands)
                        commands, size = [], 0
                    commands.append(f"send-keys -t {self.pane_id} -H " + " ".join(f"{c:02x}" for c in part))
                    size += len(part)
            if size >= CHUNK_BYTES:
                self._send(commands)
                commands, size = [], 0
        if commands:
            self._send(commands)

    def resize(self, rows: int, cols: int) -> None:
        """Watchers never resize the pane: deliberately a no-op."""
        return None

    def close(self) -> None:
        r = self._tmux("display-message", "-p", "-t", self.pane_id, "#{pane_pid}")
        if r.returncode == 0 and r.stdout.strip() == str(self.pane_pid).encode():
            self._tmux("pipe-pane", "-t", self.pane_id)  # no command: closes the pipe
        os.close(self.fd)
        self.fifo.unlink(missing_ok=True)
        self.fifo.parent.rmdir()


def _split_cmds(commands: list[str]) -> list[str]:
    """argv form of several tmux commands (negative control only)."""
    argv: list[str] = []
    for c in commands:
        if argv:
            argv.append(";")
        argv += shlex.split(c)
    return argv


def open_relay(socket_path: str, pane_id: str, env: dict, guard: bool = True) -> Relay:
    def tmux(*args: str) -> bytes:
        r = subprocess.run([TMUX, "-S", socket_path, *args], env=env,
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        if r.returncode != 0:
            raise Refused(r.stderr.decode(errors="replace").strip())
        return r.stdout

    resolved, pid, piped = tmux("display-message", "-p", "-t", pane_id,
                                "#{pane_id} #{pane_pid} #{pane_pipe}").decode().split()
    if resolved != pane_id:
        raise Refused(f"{pane_id} resolved to {resolved}")
    if piped != "0":
        raise Refused("pane already has a pipe (one pipe per pane: the product needs one fan-out)")
    start = _start_time(int(pid))
    d = Path(tempfile.mkdtemp(prefix="spike-relay-"))
    fifo = d / "out"
    os.mkfifo(fifo, 0o600)
    fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    tmux("pipe-pane", "-O", "-t", pane_id, f"exec cat > {shlex.quote(str(fifo))}")
    return Relay(socket_path, pane_id, int(pid), start, fifo, fd, env, guard)
