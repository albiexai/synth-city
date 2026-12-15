"""Supervisor spawning and discovery stay on their own tmux server."""

from datetime import datetime
import os
import shutil
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateIndex

from app.models.database import SupervisorSession
from app.services.agent_bridge import discovery, spawn
from app.services.providers.base import SpawnCommandOptions
from app.services.supervisor_sessions import store
from app.utils import peer_process


@pytest.mark.parametrize("dialect", [postgresql.dialect(), sqlite.dialect()])
def test_active_actor_index_has_the_same_predicate_on_both_databases(dialect):
    index = next(i for i in SupervisorSession.__table__.indexes if i.name == "uix_supervisor_session_active_actor")
    ddl = str(CreateIndex(index).compile(dialect=dialect))
    assert ddl.startswith("CREATE UNIQUE INDEX")
    assert ddl.endswith("ON supervisor_sessions (actor_id) WHERE ended_at IS NULL")


@pytest.mark.asyncio
async def test_one_live_session_per_actor(db):
    values = dict(actor_id=7, owner_user_id=2, preset_id=3, scope_id=4, provider="codex-cli")
    record = SupervisorSession(**values)
    db.add(record)
    await db.flush()
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            db.add(SupervisorSession(**values))
            await db.flush()
    assert await store.active_for_actor(db, 7) is record
    record.ended_at = datetime.utcnow()
    await db.flush()
    replacement = SupervisorSession(**values)
    db.add(replacement)
    await db.flush()
    assert await store.active_for_actor(db, 7) is replacement


@pytest.fixture
def isolated_tmux(monkeypatch, tmp_path):
    binary = shutil.which("tmux", path=os.defpath)
    if binary is None:
        pytest.skip("tmux is unavailable")
    label = f"s4a-{uuid4().hex[:12]}"
    legacy = (binary, "-f", "/dev/null", "-L", label + "-legacy")
    supervisor = (binary, "-f", "/dev/null", "-L", label + "-supervisor")
    env = {key: value for key, value in os.environ.items() if key not in {"TMUX", "TMUX_PANE"}}
    env["TMUX_TMPDIR"] = str(tmp_path.parent)

    def run(argv, **kwargs):
        if tuple(argv[:len(supervisor)]) not in (legacy, supervisor):
            assert argv[0] == "tmux"
            argv = [*legacy, *argv[1:]]
        return subprocess.run(argv, env=env, **kwargs)

    fake = SimpleNamespace(run=run, SubprocessError=subprocess.SubprocessError, TimeoutExpired=subprocess.TimeoutExpired)
    for module in (spawn, discovery, peer_process):
        monkeypatch.setattr(module, "subprocess", fake)
        monkeypatch.setattr(module, "supervisor_tmux_command", lambda: supervisor)
    try:
        for server in (legacy, supervisor):
            subprocess.run([*server, "new-session", "-d", "-s", "sentinel", "sleep", "30"],
                           env=env, capture_output=True, check=True, timeout=5)
        yield legacy
    finally:
        for server in (legacy, supervisor):
            subprocess.run([*server, "kill-server"], env=env, capture_output=True, timeout=5)


@pytest.mark.parametrize("remove_isolation", [False, True])
def test_spawn_and_discovery_use_the_private_supervisor_server(isolated_tmux, monkeypatch, tmp_path, remove_isolation):
    provider = SimpleNamespace(
        id="codex-cli", display_name="Test process",
        build_spawn_command=lambda options: ["sleep", "30"], build_spawn_env=lambda options: {},
        is_process_match=lambda command, pid: True,
    )
    monkeypatch.setattr(spawn, "get_provider", lambda name: provider)
    monkeypatch.setattr(discovery, "get_providers", lambda: [provider])
    monkeypatch.setattr(discovery, "_team_context_for_session", lambda *args: {})
    if remove_isolation:
        monkeypatch.setattr(spawn, "supervisor_tmux_command", lambda: isolated_tmux)
    name = "synth-supervisor-7-8"
    result = spawn.spawn_session(
        "codex-cli", SpawnCommandOptions(directory=str(tmp_path), mode="plain"),
        session_name=name, supervisor=True,
    )
    assert result["pane_id"].startswith("%")
    assert result["pane_pid"] > 0

    def assert_isolated():
        assert name not in {entry.session_name for entry in peer_process.list_tmux_panes()}
        assert name in {entry.session_name for entry in peer_process.list_tmux_panes(supervisor_server=True)}
        assert name not in {entry["session_name"] for entry in discovery.discover_agent_sessions()}
        managed = discovery.discover_agent_sessions(supervisor_server=True)
        assert any(pane["session_name"] == name and pane["supervisor"] for pane in managed)

    if remove_isolation:
        with pytest.raises(AssertionError):
            assert_isolated()
    else:
        assert_isolated()
        assert spawn.kill_session(name, supervisor=True)["killed"] is True
