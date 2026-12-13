"""The IH-3 routes preserve the current operator boundary."""
import json
from datetime import UTC, datetime

import httpx
import pytest

from app.config import Settings, settings
from app.database import get_db
from app.main import app
from app.services.installation import engine, runner as runner_module
from tests.agent_teams.test_github_verification_service import db  # noqa: F401


PATH = "/api/v1/installation/checks"
SETTINGS_PATH = "/api/v1/installation/settings"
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
async def test_refresh_open_without_key(monkeypatch, db):
    called = []

    async def fixture_db():
        yield db

    async def refresh():
        called.append(True)
        return []

    monkeypatch.setitem(app.dependency_overrides, get_db, fixture_db)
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


def _result(check_id, state, severity="required", subject=None):
    return engine.CheckResult(
        id=check_id, subject=subject, area="fixture", severity=severity, state=state,
        summary="fixture evidence", evidence={}, fix=None, checked_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_checks_response_has_the_h2_shape_and_counts(monkeypatch):
    monkeypatch.setattr(settings, "operator_token", "")
    now = datetime.now(UTC)
    cache = engine.CheckCache(60, now)
    cache.store([
        _result("a", "fail"), _result("b", "fail", severity="recommended"), _result("c", "warn"),
        _result("d", "unknown"), _result("e", "pass"), _result("f", "pass", subject="scope:1"),
    ], now)
    monkeypatch.setattr(engine, "check_cache", cache)
    monkeypatch.setattr(runner_module.installation_runner, "layout", None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        body = (await client.get(PATH)).json()
    assert {"mode", "layout", "cache_state", "checked_at", "interval_seconds", "counts", "results"} <= body.keys()
    assert body["cache_state"] == "fresh" and body["interval_seconds"] == settings.installation_check_interval_seconds
    assert set(body["layout"]) == {"source", "path", "errors"}
    # A failing recommended check is a warning: only a required failure counts as failing.
    assert body["counts"] == {"required_failing": 1, "unknown": 1, "warn": 2, "pass": 2}
    assert len(body["results"]) == 6


@pytest.mark.asyncio
async def test_installation_settings_read_needs_key_when_configured(monkeypatch, tmp_path):
    monkeypatch.setitem(Settings.model_config, "env_file", str(tmp_path / ".env"))
    monkeypatch.setattr(settings, "operator_token", "operator-fixture")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        denied = await client.get(SETTINGS_PATH)
        assert denied.status_code == 401
        assert denied.json() == {"detail": "operator_token_required"}
        allowed = await client.get(SETTINGS_PATH, headers=OPERATOR_HEADER)
        assert allowed.status_code == 200
        assert "operator-fixture" not in allowed.text
        rows = {row["name"]: row for row in allowed.json()["rows"]}
        assert rows["operator_token"]["is_set"] and rows["operator_token"]["value"] is None
        assert allowed.json()["dotenv"] == "missing"

        # A value the controller would refuse is reported by field name only, with no restart advice.
        (tmp_path / ".env").write_text("port=oops-value-1234\n")
        refused = (await client.get(SETTINGS_PATH, headers=OPERATOR_HEADER)).json()
        assert refused["dotenv"] == "invalid" and refused["invalid_fields"] == ["port"] and refused["restart_needed"] == 0
        assert "oops-value-1234" not in json.dumps(refused)

        monkeypatch.setattr(settings, "operator_token", "")
        keyless = await client.get(SETTINGS_PATH)
        assert keyless.status_code == 200
