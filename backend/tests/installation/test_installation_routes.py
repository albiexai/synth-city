"""The IH-3 routes preserve the current operator boundary."""
from datetime import UTC, datetime

import httpx
import pytest

from app.config import settings
from app.main import app
from app.services.installation import engine, runner as runner_module


PATH = "/api/v1/installation/checks"
OPERATOR_HEADER = {"X-Synth-City-Operator-Token": "operator-fixture"}


@pytest.mark.asyncio
async def test_installation_checks_read_needs_key_when_configured(monkeypatch):
    monkeypatch.setattr(settings, "operator_token", "operator-fixture")
    now = datetime.now(UTC)
    cache = engine.CheckCache(60, now)
    cache.store([engine.CheckResult(
        id="fixture", subject=None, area="fixture", severity="required", state="pass",
        summary="fixture evidence", evidence={}, fix=None, checked_at=now,
    )], now)
    monkeypatch.setattr(engine, "check_cache", cache)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        denied = await client.get(PATH)
        assert denied.status_code == 401
        assert denied.json() == {"detail": "operator_token_required"}
        allowed = await client.get(PATH, headers=OPERATOR_HEADER)
        assert allowed.status_code == 200
        assert [row["id"] for row in allowed.json()["results"]] == ["fixture"]


@pytest.mark.asyncio
async def test_refresh_open_without_key(monkeypatch):
    called = []

    async def refresh():
        called.append(True)
        return []

    monkeypatch.setattr(runner_module.installation_runner, "refresh", refresh)
    monkeypatch.setattr(settings, "operator_token", "")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        keyless = await client.post(f"{PATH}/refresh")
        assert keyless.status_code == 200
        assert called == [True]

        monkeypatch.setattr(settings, "operator_token", "operator-fixture")
        denied = await client.post(f"{PATH}/refresh")
        assert denied.status_code == 401
        assert denied.json() == {"detail": "operator_token_required"}
        assert called == [True]
        allowed = await client.post(f"{PATH}/refresh", headers=OPERATOR_HEADER)
        assert allowed.status_code == 200
        assert called == [True, True]
