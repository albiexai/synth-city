from pathlib import Path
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
