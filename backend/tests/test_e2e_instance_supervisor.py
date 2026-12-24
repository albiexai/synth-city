"""A disposable E2E instance starts a Supervisor on its own second tmux server (#2810).

The instance runs from a temporary tree, so that it needs no built frontend. Every tmux call here
goes through scripts/e2e/supervisor-tmux.py, which uses only the socket that it is given.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest
from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "scripts" / "e2e" / "supervisor-tmux.py"
TMUX = shutil.which("tmux", path=os.defpath)
PREFIX = "synth-supervisor-"

pytestmark = pytest.mark.skipif(TMUX is None, reason="The system tmux executable is required")


def tmux(sock: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(HELPER), TMUX, str(sock), *args], capture_output=True, text=True, timeout=20,
    )


def state(sock: Path) -> str:
    return tmux(sock, "--probe-socket-state").stdout.strip()


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def foreign_layout(root: Path) -> None:
    """Another installation's layout in the instance HOME, with a stream folder that must be refused."""
    other = root / "other-installation"
    (other / "supervisor-streams").mkdir(parents=True)
    (other / "supervisor-streams").chmod(0o755)
    layout = root / "home" / ".config" / "albiex-synth-city" / "layout.toml"
    layout.parent.mkdir(parents=True)
    layout.write_text(
        'mode = "quick_start"\ncontroller_user = "other"\nagent_user = "other"\n'
        f"install_root = '{other}'\nstate_dir = '{other}'\nwork_root = '{other}'\n"
    )


@pytest.fixture
def instance(tmp_path):
    tree = tmp_path / "tree"
    (tree / "frontend" / "dist").mkdir(parents=True)
    (tree / "frontend" / "dist" / "index.html").write_text("<!doctype html>")
    for name in ("scripts", "backend"):
        (tree / name).symlink_to(ROOT / name)
    # A short path: a tmux socket name has a small limit.
    root = Path(tempfile.mkdtemp(prefix="sc-e2e-", dir="/tmp"))
    (root / ".deck-e2e-root").touch()
    foreign_layout(root)
    port, log = free_port(), tmp_path / "instance.log"
    env = {
        "PATH": os.defpath, "HOME": str(tmp_path), "E2E_ROOT": str(root), "E2E_PORT": str(port),
        "E2E_TMUX": TMUX, "E2E_SIGNIN": "1", "E2E_SKIP_BUILD": "1", "E2E_KEEP_ROOT": "1", "PYTHON": sys.executable,
    }
    with log.open("w") as output:
        process = subprocess.Popen(
            ["bash", str(tree / "scripts" / "e2e-instance.sh")], env=env, stdout=output, stderr=output,
        )
    client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30, trust_env=False)
    try:
        deadline = time.monotonic() + 90
        while True:
            assert process.poll() is None and time.monotonic() < deadline, log.read_text()[-4000:]
            try:
                if client.get("/health").status_code == 200:
                    break
            except httpx.TransportError:
                pass
            time.sleep(0.2)
        yield process, client, root, log
    finally:
        client.close()
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=30)
        for name in ("deck-e2e.sock", "deck-e2e-supervisor.sock"):
            if state(root / "tmux" / name) == "present":  # a failed test must not leave a server
                tmux(root / "tmux" / name, "kill-server")
        shutil.rmtree(root, ignore_errors=True)


def sign_in(client: httpx.Client) -> int:
    """The fake GitHub's device flow, as the first administrator. Returns the user id."""
    start = client.post("/api/v1/auth/github/device/start").raise_for_status().json()
    client.get("/_e2e_github/login/device", params={"user_code": start["user_code"], "login": "e2e-admin"}).raise_for_status()
    for _ in range(10):
        time.sleep(start["interval"])
        poll = client.post("/api/v1/auth/github/device/poll", json={"handle": start["handle"]})
        if poll.status_code == 200:
            client.headers["X-Synth-City-User-Session"] = poll.json()["session_token"]
            return poll.json()["user"]["user_id"]
    pytest.fail(f"the test sign-in did not finish: {poll.status_code} {poll.text}")


def output_after_snapshot(client: httpx.Client, session_id: int) -> bytes:
    path = f"/api/v1/supervisor-sessions/{session_id}/terminal"
    ticket = client.get(f"{path}-ticket", params={"purpose": "type"}).raise_for_status().json()["token"]
    base = str(client.base_url).rstrip("/")
    seen, texts = b"", []
    with connect(
        base.replace("http", "ws", 1) + f"{path}?purpose=type", subprotocols=[f"deck-terminal.{ticket}"],
        origin=base, proxy=None,
    ) as ws:
        ws.send(json.dumps({"type": "mode", "readOnly": False}))
        while not isinstance(ws.recv(timeout=15), bytes):  # the snapshot
            pass
        ws.send(b"after-the-snapshot\r")
        deadline = time.monotonic() + 15
        try:
            while b"after-the-snapshot" not in seen and time.monotonic() < deadline:
                frame = ws.recv(timeout=15)
                if isinstance(frame, bytes):
                    seen += frame
                else:
                    texts.append(frame)
        except TimeoutError:
            pass
    assert b"after-the-snapshot" in seen, f"no live output after the snapshot: {texts}"
    return seen


def test_supervisor_runs_on_its_own_server_with_the_instance_layout(instance):
    process, client, root, log = instance
    agents, supervisors = root / "tmux" / "deck-e2e.sock", root / "tmux" / "deck-e2e-supervisor.sock"
    user_id = sign_in(client)
    client.post("/api/v1/agent-teams/presets/2/directors", json={"user_id": user_id}).raise_for_status()
    assert state(supervisors) == "absent"

    launched = client.post("/api/v1/supervisor-sessions", json={"preset_id": 2, "scope_id": 2, "provider": "claude-code"})
    assert launched.status_code == 201, f"{launched.text}\n{log.read_text()[-4000:]}"
    session_id = launched.json()["id"]
    assert client.get(f"/api/v1/supervisor-sessions/{session_id}").raise_for_status().json()["state"] == "running"
    assert state(supervisors) == "present"
    mine = tmux(supervisors, "list-sessions", "-F", "#{session_name}").stdout.split()
    theirs = tmux(agents, "list-sessions", "-F", "#{session_name}").stdout.split()
    assert [name.startswith(PREFIX) for name in mine] == [True], mine
    assert theirs and not any(name.startswith(PREFIX) for name in theirs), theirs
    # An option of a command is not a socket override.
    assert tmux(supervisors, "capture-pane", "-p", "-S", "-5", "-t", mine[0]).returncode == 0

    output_after_snapshot(client, session_id)

    process.terminate()
    process.wait(timeout=30)
    assert (state(agents), state(supervisors)) == ("absent", "absent")


@pytest.mark.parametrize("override", [["-S", "other"], ["-Sother"], ["-L", "other"], ["-vLother"], ["-u", "-S", "other"]])
def test_supervisor_server_refuses_another_socket(tmp_path, override):
    sock = tmp_path / "s"
    result = tmux(sock, *override, "new-session", "-d")
    assert result.returncode == 1 and "refusing" in result.stderr
    assert not sock.exists()
