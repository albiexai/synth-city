import asyncio
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import access_revocation as revocation
from app.services.bridge_terminal_tokens import TicketPrincipal

@pytest.fixture
def live_connections():
    connections = [
        revocation.LiveConnection(str(user_id), TicketPrincipal(user_id, None, False),
                                  "fixture:0.0", None, None, False, AsyncMock())
        for user_id in (1, 2)
    ]
    for conn in connections:
        revocation.register(conn)
    try:
        yield connections
    finally:
        for conn in connections:
            revocation.unregister(conn.connection_id)


@pytest.mark.asyncio
async def test_recheck_closes_only_failing_connections(db, live_connections, monkeypatch):
    async def current_authority(_db, principal, **_kwargs):
        return principal.user_id == 2

    monkeypatch.setattr(revocation, "still_allowed", current_authority)
    assert await revocation.recheck() == 1
    denied, allowed = live_connections
    denied.close.assert_awaited_once_with("access_ended")
    allowed.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_rolled_back_change_closes_nothing(db, live_connections, monkeypatch):
    check = AsyncMock(side_effect=AssertionError("Rollback must not recheck authority"))
    monkeypatch.setattr(revocation, "still_allowed", check)
    async with db.begin():
        async with db.begin_nested():
            revocation.recheck_after_commit(db, user_id=1)
        await db.rollback()
    await revocation.drain()
    check.assert_not_awaited()
    for conn in live_connections:
        conn.close.assert_not_awaited()


def test_controller_service_is_single_process():
    unit = Path(__file__).resolve().parents[3] / "scripts/product-factory/albiex-synth-city-product.service"
    [command] = [line for line in unit.read_text(encoding="utf-8").splitlines() if line.startswith("ExecStart=")]
    assert "--workers" not in command


@pytest.mark.asyncio
@pytest.mark.parametrize("remove_recheck", [
    False,
    pytest.param(True, marks=(pytest.mark.removal_probe,
        pytest.mark.xfail(strict=True, raises=AssertionError, reason="Every sweep interval must recheck the registry."))),
])
async def test_revocation_sweep_rechecks_on_each_interval(monkeypatch, remove_recheck):
    intervals, checks = [], []
    sleeping = asyncio.Event()

    async def sleep(seconds):
        intervals.append(seconds)
        if len(intervals) == 3:
            sleeping.set()
            await asyncio.Future()

    async def recheck():
        if not remove_recheck:
            checks.append(len(intervals))

    monkeypatch.setattr(revocation, "asyncio", SimpleNamespace(
        sleep=sleep, create_task=asyncio.create_task, gather=asyncio.gather,
    ))
    monkeypatch.setattr(revocation, "recheck", recheck)
    async with revocation.revocation_sweep():
        await asyncio.wait_for(sleeping.wait(), timeout=1)

    assert intervals == [10, 10, 10]
    assert checks == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("test_instance,skip_sweep", [
    (False, False), (True, False),
    pytest.param(False, True, marks=(pytest.mark.removal_probe,
        pytest.mark.xfail(strict=True, raises=AssertionError, reason="A normal controller must start the sweep."))),
])
async def test_lifespan_starts_revocation_sweep_only_on_normal_controller(monkeypatch, test_instance, skip_sweep):
    from app import main
    from app.services import provider_upgrade
    from app.services.cc_bridge import pty_relay

    calls = []

    @asynccontextmanager
    async def local_component(*_args, **_kwargs):
        yield object()

    @asynccontextmanager
    async def observe_sweep():
        calls.append("start")
        yield
        calls.append("stop")

    monkeypatch.setattr(main.settings, "test_instance", test_instance)
    monkeypatch.setattr(main, "AsyncSessionLocal", local_component)
    monkeypatch.setattr(main, "GithubRateLimitHistory", lambda _session: SimpleNamespace(
        install_on_startup=nullcontext, marker_id=None, close=AsyncMock(),
    ))
    monkeypatch.setattr(main, "memory_diagnostics", local_component)
    monkeypatch.setattr(main, "engine", SimpleNamespace(dispose=AsyncMock()))
    monkeypatch.setattr(main, "init_db", AsyncMock())
    monkeypatch.setattr(main, "stop_live_snapshot_reads", AsyncMock())
    monkeypatch.setattr(main, "installation_runner_lifespan", local_component)
    monkeypatch.setattr(main, "campaign_finish_poller", local_component)
    monkeypatch.setattr(main, "host_levels", SimpleNamespace(running=local_component))  # reads no real disk
    monkeypatch.setattr(main, "revocation_sweep", local_component if skip_sweep else observe_sweep)
    monkeypatch.setattr(main.agent_bridge_attachment_service, "cleanup_expired", AsyncMock())
    monkeypatch.setattr(main, "github_dispatch_scheduler", SimpleNamespace(start=AsyncMock(), shutdown=AsyncMock()))
    monkeypatch.setattr(main, "test_instance_campaign_poller", SimpleNamespace(start=AsyncMock(), shutdown=AsyncMock()))
    monkeypatch.setattr(provider_upgrade, "upgrade_providers", AsyncMock())
    monkeypatch.setattr(pty_relay, "cleanup_orphaned_relays", lambda: None)
    monkeypatch.setattr(pty_relay, "close_all_relays", AsyncMock())

    async with main.lifespan(main.app):
        assert calls == ([] if test_instance else ["start"])
    assert calls == ([] if test_instance else ["start", "stop"])
