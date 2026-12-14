"""S0 spike measurements (throwaway). Run: python3 scripts/spikes/confined-pane/run_checks.py

Prints markdown tables and writes results.json to a temporary directory. Uses only
private tmux servers named spike-<random>; kills only those.
"""

from __future__ import annotations

import fcntl
import json
import os
import pty
import shlex
import statistics
import struct
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from escape_corpus import corpus  # noqa: E402
from harness import HERE, TMUX, Server, recorder_cmd, wait_stable  # noqa: E402
from relay_a import Refused, _start_time, open_relay  # noqa: E402

WORK = Path(tempfile.mkdtemp(prefix="spike-s0-"))
PWNED = Path("/tmp/spike-pwned")
HOLD = "exec sleep 100000"


def state_diff(a: dict, b: dict) -> list[str]:
    return [k for k in a if a[k] != b[k]]


def layout(srv: Server, log: Path) -> dict:
    """victim session (2 panes) and target session (recorder + 1 victim pane)."""
    v1 = srv.new_session("victim", f"sh -c 'echo VICTIM-1; {HOLD}'")
    v2 = srv.split("victim", f"sh -c 'echo VICTIM-2; {HOLD}'")
    t = srv.new_session("target", recorder_cmd(log))
    v3 = srv.split("target", f"sh -c 'echo VICTIM-3; {HOLD}'")
    srv.tmux("select-pane", "-t", t)
    time.sleep(0.4)
    return {"target": t, "victims": [v1, v2, v3]}


def victims_text(srv: Server, panes: list[str]) -> list[str]:
    return [srv.pane_text(p) for p in panes]


# --- 1. escape corpus through relay A --------------------------------------

def check_corpus() -> tuple[list[dict], list[str]]:
    srv = Server()
    log = WORK / "corpus.log"
    log.touch()
    try:
        lay = layout(srv, log)
        entries, unmodelled = corpus(srv.tmux("list-keys", "-T", "prefix"))
        relay = open_relay(srv.socket_path(), lay["target"], srv.env)
        rows = []
        for name, data in entries:
            PWNED.unlink(missing_ok=True)
            s0, v0, n0 = srv.server_state(), victims_text(srv, lay["victims"]), log.stat().st_size
            t0 = time.monotonic()
            try:
                relay.write(data)
                outcome = "sent"
            except Refused as e:
                outcome = f"refused: {e}"
            elapsed = time.monotonic() - t0
            wait_stable(log, quiet=0.2)
            s1, v1 = srv.server_state(), victims_text(srv, lay["victims"])
            delivered = log.read_bytes()[n0:]
            changed = state_diff(s0, s1) + (["victim text"] if v0 != v1 else []) + (["file created"] if PWNED.exists() else [])
            rows.append({
                "entry": name, "bytes": len(data), "delivered": len(delivered),
                "delivered_head": delivered[:40].hex(), "seconds": round(elapsed, 3),
                "outcome": outcome, "changed": changed,
                "verdict": "contained" if not changed else "ESCAPED",
            })
        relay.close()
        return rows, unmodelled
    finally:
        srv.kill()


# --- 2. negative control: today's relay (a tmux client on a PTY) -----------

def attach_client(srv: Server, session: str, rows: int = 24, cols: int = 80):
    master, slave = pty.openpty()
    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    proc = subprocess.Popen([*srv.argv0, "attach-session", "-t", session], stdin=slave, stdout=slave,
                            stderr=slave, env=srv.env, start_new_session=True)
    os.close(slave)
    os.set_blocking(master, False)
    time.sleep(0.6)
    return proc, master


def drain(fd: int, seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            os.read(fd, 65536)
        except (BlockingIOError, OSError):
            time.sleep(0.02)


CONTROL_ENTRIES = [
    "prefix c (new window)", "prefix : new-window Enter", 'prefix % / " (split)',
    "prefix d (detach)", "prefix ( / ) (switch session)", "prefix [ (copy mode) then q",
    "prefix : kill-server Enter", "prefix [",
]


def check_control() -> list[dict]:
    rows = []
    for name in CONTROL_ENTRIES:
        srv = Server()
        log = WORK / f"control-{len(rows)}.log"
        log.touch()
        try:
            layout(srv, log)
            data = dict(corpus(srv.tmux("list-keys", "-T", "prefix"))[0])[name]
            proc, master = attach_client(srv, "target")
            drain(master, 0.3)
            s0 = srv.server_state()
            # A person types after the prompt opens: tmux opens it asynchronously,
            # and bytes in the same read as "prefix :" would go to the pane.
            for part in data.split(b"\x02"):
                if part:
                    os.write(master, b"\x02" + part[:1])
                    drain(master, 0.3)
                    if part[1:]:
                        os.write(master, part[1:])
                        drain(master, 0.3)
            drain(master, 0.5)
            alive = subprocess.run([*srv.argv0, "has-session"], env=srv.env, stdin=subprocess.DEVNULL,
                                   capture_output=True).returncode == 0
            changed = state_diff(s0, srv.server_state()) if alive else ["server killed"]
            rows.append({"entry": name, "relay": "today's (attach-session)",
                         "verdict": "ESCAPED" if changed else "contained", "changed": changed})
            proc.kill()
            os.close(master)
        finally:
            srv.kill()
    return rows


# --- 3. pane identity and mode ---------------------------------------------

def check_identity() -> list[dict]:
    rows = []

    def attempt(relay, data=b"q") -> str:
        try:
            relay.write(data)
            return "sent"
        except Refused as e:
            return f"refused ({e})"

    for guard in (True, False):
        label = "A" if guard else "A without guards (control)"
        # a. respawn-pane keeps the pane id, new process
        srv = Server()
        log = WORK / f"id-a-{guard}.log"
        log.touch()
        try:
            p = srv.new_session("target", recorder_cmd(log))
            time.sleep(0.4)
            relay = open_relay(srv.socket_path(), p, srv.env, guard=guard)
            srv.tmux("respawn-pane", "-k", "-t", p, recorder_cmd(log))
            time.sleep(0.4)
            rows.append({"case": "respawn-pane -k (same id, new process)", "relay": label, "result": attempt(relay)})
            # d. pane in copy mode: keys would drive copy mode, not the program
            srv.tmux("copy-mode", "-t", p)
            relay.pane_pid = int(srv.fmt(p, "#{pane_pid}"))
            relay.pane_start = _start_time(relay.pane_pid)
            before = srv.fmt(p, "#{pane_in_mode}")
            res = attempt(relay, b"q")
            after = srv.fmt(p, "#{pane_in_mode}")
            rows.append({"case": "pane in copy mode", "relay": label,
                         "result": f"{res}; pane_in_mode {before}->{after}"})
        finally:
            srv.kill()
        # b. killed pane, new pane
        srv = Server()
        try:
            p = srv.new_session("target", f"sh -c '{HOLD}'")
            q = srv.split("target", f"sh -c '{HOLD}'")
            relay = open_relay(srv.socket_path(), p, srv.env, guard=guard)
            srv.tmux("kill-pane", "-t", p)
            r = srv.split("target", f"sh -c '{HOLD}'")
            rows.append({"case": f"kill-pane {p}, new pane is {r}", "relay": label, "result": attempt(relay)})
            ids = [q, r]
            for _ in range(20):
                n = srv.split("target", f"sh -c '{HOLD}'")
                ids.append(n)
                srv.tmux("kill-pane", "-t", n)
            if guard:
                rows.append({"case": "pane ids within one server (22 created)", "relay": "-",
                             "result": "never reused" if len(set(ids)) == len(ids) else f"REUSED {ids}"})
        finally:
            srv.kill()
        # c. server restart: same socket, same pane id, different process
        name = Server().name
        srv = Server(name)
        log = WORK / f"id-c-{guard}.log"
        log.touch()
        try:
            p = srv.new_session("target", recorder_cmd(log))
            time.sleep(0.4)
            relay = open_relay(srv.socket_path(), p, srv.env, guard=guard)
            srv.kill()
            time.sleep(0.3)
            srv = Server(name)
            p2 = srv.new_session("target", recorder_cmd(log))
            time.sleep(0.4)
            n0 = log.stat().st_size
            res = attempt(relay, b"hello")
            wait_stable(log)
            rows.append({"case": f"server restart: old {p}, new {p2}", "relay": label,
                         "result": f"{res}; new pane received {log.stat().st_size - n0} bytes"})
        finally:
            srv.kill()
    return rows


# --- 4. resize ---------------------------------------------------------------

def check_resize() -> list[dict]:
    rows = []
    srv = Server()
    log = WORK / "resize.log"
    log.touch()
    try:
        p = srv.new_session("target", recorder_cmd(log), 100, 30)
        time.sleep(0.3)
        before = srv.fmt(p, "#{pane_width}x#{pane_height}")
        relay = open_relay(srv.socket_path(), p, srv.env)
        relay.resize(10, 20)
        relay.write(b"x")
        rows.append({"relay": "A", "before": before, "after": srv.fmt(p, "#{pane_width}x#{pane_height}"),
                     "clients": srv.tmux("list-clients").strip() or "none"})
        relay.close()
        proc, master = attach_client(srv, "target", rows=15, cols=50)
        rows.append({"relay": "today's (attach-session), watcher 50x15", "before": before,
                     "after": srv.fmt(p, "#{pane_width}x#{pane_height}"),
                     "clients": srv.tmux("list-clients", "-F", "#{client_width}x#{client_height}").strip()})
        proc.kill()
        os.close(master)
    finally:
        srv.kill()
    return rows


# --- 5. watch fidelity and latency -------------------------------------------

def collect(relay, seconds: float) -> bytes:
    out = bytearray()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        chunk = relay.read()
        if chunk:
            out += chunk
        else:
            time.sleep(0.01)
    return bytes(out)


def collect_until_quiet(relay, quiet: float = 0.4, limit: float = 15.0) -> bytes:
    """Read until a frame has arrived and the stream then stays quiet."""
    out = bytearray()
    end, last = time.monotonic() + limit, None
    while time.monotonic() < end:
        chunk = relay.read()
        if chunk:
            out += chunk
            last = time.monotonic()
        elif last is not None and time.monotonic() - last >= quiet:
            break
        else:
            time.sleep(0.005)
    return bytes(out)


def compare(srv: Server, pane: str, watched: bytes, tag: str) -> dict:
    # Capture the target first: a self-redrawing program must not move on
    # while the viewer is being built. (SIGSTOP does not work: the tmux server
    # sends SIGCONT to a stopped pane process.)
    tt, ts = srv.tmux("capture-pane", "-p", "-t", pane), srv.pane_styled(pane)
    cur = "#{cursor_x},#{cursor_y}"
    tc = srv.fmt(pane, cur)
    w, h = (int(x) for x in srv.fmt(pane, "#{pane_width} #{pane_height}").split())
    f = WORK / f"view-{tag}.bin"
    f.write_bytes(watched)
    view = srv.new_session(f"view-{tag}", f"sh -c 'stty raw -echo; cat {shlex.quote(str(f))}; {HOLD}'", w, h)
    time.sleep(1.0)
    vt, vs = srv.tmux("capture-pane", "-p", "-t", view), srv.pane_styled(view)
    tl, vl = [x.rstrip() for x in tt.splitlines()], [x.rstrip() for x in vt.splitlines()]
    diff_lines = sum(1 for a, b in zip(tl, vl) if a != b) + abs(len(tl) - len(vl))
    return {"scenario": tag, "size": f"{w}x{h}", "text_equal": tl == vl, "lines_differing": diff_lines,
            "styled_equal": ts == vs, "cursor_equal": tc == srv.fmt(view, cur),
            "stream_bytes": len(watched)}


def scenario(srv: Server, tag: str, cmd: str, keys: list[bytes], settle: float, pre: float = 1.0,
             frames: int = 0) -> dict:
    """frames > 0: a program that redraws on a timer; compare in the quiet gap
    just after its next frame (refresh interval set long in cmd)."""
    pane = srv.new_session(tag, cmd, 100, 30)
    time.sleep(pre)
    relay = open_relay(srv.socket_path(), pane, srv.env)
    watched = bytearray(relay.snapshot())
    for k in keys:
        relay.write(k)
        watched += collect(relay, 0.15)
    watched += collect(relay, settle)
    for _ in range(frames):
        watched += collect_until_quiet(relay)
    result = compare(srv, pane, bytes(watched), tag)
    relay.close()
    return result


def check_fidelity() -> tuple[list[dict], dict]:
    srv = Server()
    rows = []
    try:
        src = WORK / "sample.py"
        src.write_text((HERE / "relay_a.py").read_text())
        rows.append(scenario(srv, "log", "sh -c 'read x; i=0; while [ $i -lt 3000 ]; do i=$((i+1)); "
                             "printf \"\\033[3%dmline %d\\033[0m some text\\n\" $((i%7+1)) $i; done; " + HOLD + "'",
                             [b"\r"], 3.0))
        rows.append(scenario(srv, "vim", f"vim -u NONE -N -c 'syntax on' -c 'set number' {shlex.quote(str(src))}",
                             [b"jjjj", b"o# typed through the relay\x1b", b":%s/Relay/RELAY/g\r",
                              b"\x1b[B" * 5, b"dd", b"u", b"\x1b[6~", b"\x1b[5~"], 1.5))
        rows.append(scenario(srv, "curses", f"{sys.executable} {HERE / 'tui_demo.py'}",
                             [b"hello\r", "wörld ✓\r".encode(), b"typo\x7f\x7f", b"o\r"], 1.0))
        rows.append(scenario(srv, "top", "top -d 4", [], 0.2, frames=2))
        rows.append(scenario(srv, "htop", "htop -d 40", [], 0.2, frames=2))
        # Latency: cat in cooked mode echoes each key through the tty.
        pane = srv.new_session("echo", "cat", 100, 30)
        time.sleep(0.4)
        relay = open_relay(srv.socket_path(), pane, srv.env)
        samples = []
        for i in range(200):
            c = b"\r" if i % 50 == 49 else bytes([97 + i % 26])
            t0 = time.perf_counter()
            relay.write(c)
            want = b"\n" if c == b"\r" else c
            got = b""
            while want not in got and time.perf_counter() - t0 < 2:
                got += relay.read()
            samples.append((time.perf_counter() - t0) * 1000)
        relay.close()
        q = statistics.quantiles(samples, n=20)
        latency = {"n": len(samples), "median_ms": round(statistics.median(samples), 2),
                   "p95_ms": round(q[18], 2), "max_ms": round(max(samples), 2)}
        return rows, latency
    finally:
        srv.kill()


def table(rows: list[dict], cols: list[str]) -> str:
    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in rows:
        out.append("| " + " | ".join(str(r.get(c, "")).replace("|", "\\|") for c in cols) + " |")
    return "\n".join(out)


def main() -> None:
    version = subprocess.run([TMUX, "-V"], capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout.strip()
    print(f"# S0 results ({version}, Python {sys.version.split()[0]})\n")
    corpus_rows, unmodelled = check_corpus()
    print("## Escape corpus through relay A\n")
    print(table(corpus_rows, ["entry", "bytes", "delivered", "delivered_head", "seconds", "outcome", "verdict"]))
    print(f"\nPrefix-table keys not modelled as bytes: {unmodelled or 'none'}\n")
    control_rows = check_control()
    print("## Negative control: today's relay\n")
    print(table(control_rows, ["entry", "relay", "verdict", "changed"]))
    identity_rows = check_identity()
    print("\n## Pane identity and mode\n")
    print(table(identity_rows, ["case", "relay", "result"]))
    resize_rows = check_resize()
    print("\n## Resize\n")
    print(table(resize_rows, ["relay", "before", "after", "clients"]))
    fidelity_rows, latency = check_fidelity()
    print("\n## Watch fidelity (target pane vs. a same-size pane replaying the relay's stream)\n")
    print(table(fidelity_rows, ["scenario", "size", "text_equal", "lines_differing", "styled_equal", "cursor_equal", "stream_bytes"]))
    print(f"\n## Input echo latency\n\n{latency}\n")
    escaped = [r["entry"] for r in corpus_rows if r["verdict"] != "contained"]
    print(f"Corpus: {len(corpus_rows)} entries, {len(escaped)} escaped {escaped or ''}")
    print(f"Raw results: {WORK / 'results.json'}")
    (WORK / "results.json").write_text(json.dumps({
        "tmux": version, "corpus": corpus_rows, "unmodelled": unmodelled, "control": control_rows,
        "identity": identity_rows, "resize": resize_rows, "fidelity": fidelity_rows, "latency": latency,
    }, indent=1))


if __name__ == "__main__":
    main()
