"""A disposable E2E instance starts a Supervisor on its own second tmux server (#2810), without a shim for it (#3547).

The instance runs from a temporary tree, so that it needs no built frontend. Every tmux call here
goes through scripts/supervisor-tmux.py, which uses only the socket that it is given.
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
HELPER = ROOT / "scripts" / "supervisor-tmux.py"
TMUX = shutil.which("tmux", path=os.defpath)
PREFIX = "synth-supervisor-"

pytestmark = pytest.mark.skipif(TMUX is None, reason="The system tmux executable is required")


def tmux(sock: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(HELPER), str(sock), "", *args],
        cwd=sock.parent, env={**os.environ, "PATH": os.defpath}, capture_output=True, text=True, timeout=20,
    )


def state(sock: Path) -> str:
    return tmux(sock, "--probe-socket-state").stdout.strip()


def stop_server(sock: Path) -> None:
    """A failed test must not leave a server."""
    if sock.parent.is_dir() and state(sock) == "present":
        for name in tmux(sock, "list-sessions", "-F", "#{session_name}").stdout.split():
            tmux(sock, "kill-session", "-t", f"={name}")


def supervisor_sockets(root: Path) -> list[Path]:
    return list((root / "home" / ".albiex-synth-city").glob("tmux-*/supervisor.sock"))


def supervisor_socket(root: Path) -> Path:
    """A place where clean-up and the start of the instance look."""
    folder = root / "home" / ".albiex-synth-city" / "tmux-fixture"
    folder.mkdir(parents=True, mode=0o700)
    return folder / "supervisor.sock"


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
def root():
    # A short path: a tmux socket name has a small limit.
    path = Path(tempfile.mkdtemp(prefix="sc-e2e-", dir="/tmp"))
    (path / ".deck-e2e-root").touch()
    yield path
    for sock in (path / "tmux" / "deck-e2e.sock", *supervisor_sockets(path)):
        stop_server(sock)
    shutil.rmtree(path, ignore_errors=True)


def start_script(tmp_path: Path, root: Path, port: int) -> tuple[subprocess.Popen, Path]:
    tree = tmp_path / "tree"
    (tree / "frontend" / "dist").mkdir(parents=True)
    (tree / "frontend" / "dist" / "index.html").write_text("<!doctype html>")
    for name in ("scripts", "backend"):
        (tree / name).symlink_to(ROOT / name)
    env = {
        "PATH": os.defpath, "HOME": str(tmp_path), "E2E_ROOT": str(root), "E2E_PORT": str(port),
        "E2E_TMUX": TMUX, "E2E_SIGNIN": "1", "E2E_SKIP_BUILD": "1", "E2E_KEEP_ROOT": "1", "PYTHON": sys.executable,
    }
    log = tmp_path / "instance.log"
    with log.open("w") as output:
        process = subprocess.Popen(
            ["bash", str(tree / "scripts" / "e2e-instance.sh")], env=env, stdout=output, stderr=output,
        )
    return process, log


def stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
    process.wait(timeout=30)


@pytest.fixture
def instance(tmp_path, root):
    foreign_layout(root)
    port = free_port()
    process, log = start_script(tmp_path, root, port)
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
        yield process, client, log
    finally:
        client.close()
        stop(process)


def sign_in(client: httpx.Client) -> int:
    """The fake GitHub's device flow, as the first administrator. Returns the user id."""
    start = client.post("/api/v1/auth/github/device/start").raise_for_status().json()
    approval = {"user_code": start["user_code"], "login": "e2e-admin"}
    client.get("/_e2e_github/login/device", params=approval).raise_for_status()
    for _ in range(10):
        time.sleep(start["interval"])
        poll = client.post("/api/v1/auth/github/device/poll", json={"handle": start["handle"]})
        if poll.status_code == 200:
            client.headers["X-Synth-City-User-Session"] = poll.json()["session_token"]
            return poll.json()["user"]["user_id"]
    pytest.fail(f"the test sign-in did not finish: {poll.status_code} {poll.text}")


def output_after_snapshot(client: httpx.Client, session_id: int) -> None:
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


def test_supervisor_runs_on_its_own_server_with_the_instance_layout(instance, root):
    process, client, log = instance
    agents = root / "tmux" / "deck-e2e.sock"
    # The fake GitHub alone turns sign-in on; only required sign-in remembers sessions.
    assert client.get("/api/v1/auth/status").raise_for_status().json()["remembered_sessions"] is True
    user_id = sign_in(client)
    # The Quiet team: the Release team already has an outside Supervisor.
    client.post("/api/v1/agent-teams/presets/2/directors", json={"user_id": user_id}).raise_for_status()
    assert supervisor_sockets(root) == []

    request = {"preset_id": 2, "scope_id": 2, "provider": "claude-code"}
    launched = client.post("/api/v1/supervisor-sessions", json=request)
    assert launched.status_code == 201, f"{launched.text}\n{log.read_text()[-4000:]}"
    session_id = launched.json()["id"]
    assert client.get(f"/api/v1/supervisor-sessions/{session_id}").raise_for_status().json()["state"] == "running"
    [supervisors] = supervisor_sockets(root)
    assert state(supervisors) == "present"
    mine = tmux(supervisors, "list-sessions", "-F", "#{session_name}").stdout.split()
    theirs = tmux(agents, "list-sessions", "-F", "#{session_name}").stdout.split()
    assert [name.startswith(PREFIX) for name in mine] == [True], mine
    assert theirs and not any(name.startswith(PREFIX) for name in theirs), theirs
    # The Supervisor server gets no backend settings.
    assert "OPERATOR_TOKEN" not in tmux(supervisors, "show-environment", "-g").stdout
    # An option of a command is not a socket override.
    assert tmux(supervisors, "capture-pane", "-p", "-S", "-5", "-t", mine[0]).returncode == 0

    output_after_snapshot(client, session_id)

    stop(process)
    assert (state(agents), state(supervisors)) == ("absent", "absent")


def test_clean_up_leaves_a_server_outside_the_instance(instance, root, tmp_path):
    process, _client, _log = instance
    outside = tmp_path / "o" / "s"
    outside.parent.mkdir(mode=0o700)
    try:
        assert tmux(outside, "new-session", "-d", "sleep 60").returncode == 0
        supervisor_socket(root).symlink_to(outside)
        stop(process)
        assert state(outside) == "present"
    finally:
        stop_server(outside)


def test_instance_refuses_a_root_that_already_has_a_supervisor_socket(tmp_path, root):
    supervisor_socket(root).touch()
    process, log = start_script(tmp_path, root, free_port())
    try:
        assert process.wait(timeout=30) == 2
    finally:
        stop(process)
    assert "a Supervisor socket exists already" in log.read_text()


@pytest.mark.parametrize("override", [["-S", "{other}"], ["-S{other}"], ["-L", "o"], ["-uLo"], ["-u", "-S", "{other}"]])
def test_supervisor_server_refuses_another_socket(tmp_path, override):
    sock, other = tmp_path / "s", tmp_path / "o"
    try:
        result = tmux(sock, *(arg.format(other=other) for arg in override), "new-session", "-d", "sleep 60")
        assert result.returncode == 1 and "refusing" in result.stderr
        assert not sock.exists() and not other.exists()
    finally:
        stop_server(sock)
        stop_server(other)


def test_probe_reads_a_left_socket_as_absent_and_does_not_guess(tmp_path):
    left = socket.socket(socket.AF_UNIX)
    left.bind(str(tmp_path / "left"))
    left.close()  # as a server that ended leaves its file
    assert state(tmp_path / "left") == "absent"
    (tmp_path / "file").touch()
    result = tmux(tmp_path / "file", "--probe-socket-state")
    assert (result.returncode, result.stdout) == (1, "")
