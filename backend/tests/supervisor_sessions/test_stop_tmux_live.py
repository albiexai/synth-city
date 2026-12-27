"""#2509: stopping the only Supervisor session ends its tmux server, and the stop still completes.

Opt-in: a real tmux on a private, per-test server name. It never touches another tmux server.
"""
# ruff: noqa: F811  (`env` is the shared pytest fixture imported from the launch tests)

import os
from pathlib import Path
import subprocess
import sys

import pytest

from app.models.database import SupervisorSession
from app.services.supervisor_sessions import service, tmux
from app.services.supervisor_sessions.tmux import PaneProbe
from tests.signin_required import required_signin as required_signin
from tests.supervisor_sessions.test_launch import _launch, env as env  # noqa: F401 (env is a fixture)
from tests.users.test_user_sessions import signin_config as signin_config  # noqa: F401 (env needs it)

pytestmark = [
    pytest.mark.tmux_live,
    pytest.mark.skipif(os.environ.get("SYNTH_CITY_RUN_TMUX_LIVE") != "1", reason="opt-in private tmux check"),
    pytest.mark.asyncio,
    pytest.mark.usefixtures("required_signin"),
]

_IDLE = "import time\nwhile True:\n    time.sleep(60)\n"


@pytest.fixture
def server(private_tmux, monkeypatch):
    command, environment = private_tmux
    prefix, variables = command("supervisor-stop"), environment()
    monkeypatch.setenv("TMUX_TMPDIR", variables["TMUX_TMPDIR"])
    monkeypatch.setattr(tmux, "supervisor_tmux_command", lambda: prefix)

    def run(*args, check=True):
        return subprocess.run([*prefix, *args], env=variables, check=check, capture_output=True, text=True,
                              timeout=5)

    try:
        yield run
    finally:
        run("kill-server", check=False)


def _start(run, name):
    pane, pid = run("new-session", "-d", "-s", name, "-P", "-F", "#{pane_id} #{pane_pid}",
                    sys.executable, "-c", _IDLE).stdout.split()
    return pane, int(pid)


async def test_stopping_the_last_session_reaches_stopped_and_launch_works_again(env, server, monkeypatch):
    row = await _launch(env)
    pane, pid = _start(server, row.tmux_session)
    probe = PaneProbe()
    async with env.sessions() as db:
        record = await db.get(SupervisorSession, row.id)
        record.pane_id, record.pane_pid = pane, pid
        record.pane_proc_start = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        record.boot_id = probe.boot_id()
        await db.commit()
    assert list(probe.panes()) == [row.tmux_session]

    def kill(name, *, supervisor):
        assert name == row.tmux_session and supervisor
        server("kill-session", "-t", name)
        return {"killed": True}

    monkeypatch.setattr(env.spawner, "kill_session", kill)
    async with env.sessions() as db:
        stopped = await service.stop(db, env.principal, row.id, probe=probe, spawner=env.spawner)
    assert (stopped.state, stopped.end_reason) == ("stopped", "stopped")

    # The server exited with its last session. tmux reports it the way #2509's trial saw it.
    listing = server("list-panes", "-a", check=False)
    assert listing.returncode != 0 and listing.stderr.startswith("no server running on ")
    assert probe.panes() == {}

    # Launch on the same socket still works.
    _start(server, row.tmux_session)
    assert list(probe.panes()) == [row.tmux_session]
