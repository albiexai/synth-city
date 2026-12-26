"""The IH-3 routes: an admin reads the checks and the settings, and starts a refresh. Nobody else does."""
import json
from datetime import UTC, datetime

import pytest
import pytest_asyncio

from app.config import Settings, settings
from app.services.installation import engine, runner as runner_module
from tests.auth_clients import EMERGENCY_KEY, admin, anonymous, gated_app, member
from tests.users.test_users_api import refusal, user_store  # noqa: F401


PATH = "/api/v1/installation/checks"
SETTINGS_PATH = "/api/v1/installation/settings"


@pytest_asyncio.fixture
async def gated(user_store):  # noqa: F811
    with gated_app(user_store) as app:
        yield app


@pytest_asyncio.fixture
async def factory_admin(gated, user_store):  # noqa: F811
    async with user_store() as db, admin(gated, db) as caller:
        yield caller


async def assert_only_an_admin(app, store, method, path):
    async with store() as db, member(app, db) as person, anonymous(app) as nobody:
        assert refusal(await person.request(method, path)) == (403, "admin_required")
        assert refusal(await nobody.request(method, path)) == (401, "signin_required")


@pytest.mark.asyncio
async def test_installation_checks_read_needs_an_admin(gated, factory_admin, user_store, monkeypatch):  # noqa: F811
    now = datetime.now(UTC)
    cache = engine.CheckCache(60, now)
    cache.store([engine.CheckResult(
        id="fixture", subject=None, area="fixture", severity="required", state="pass",
        summary="fixture evidence", evidence={}, fix=None, checked_at=now,
    )], now)
    monkeypatch.setattr(engine, "check_cache", cache)
    await assert_only_an_admin(gated, user_store, "GET", PATH)
    allowed = await factory_admin.get(PATH)
    assert allowed.status_code == 200
    assert [row["id"] for row in allowed.json()["results"]] == ["fixture"]


@pytest.mark.asyncio
async def test_refresh_needs_an_admin(gated, factory_admin, user_store, monkeypatch):  # noqa: F811
    called = []

    async def refresh():
        called.append(True)
        return []

    monkeypatch.setattr(runner_module.installation_runner, "refresh", refresh)
    await assert_only_an_admin(gated, user_store, "POST", f"{PATH}/refresh")
    assert called == []
    assert (await factory_admin.post(f"{PATH}/refresh")).status_code == 200
    assert called == [True]


def _result(check_id, state, severity="required", subject=None):
    return engine.CheckResult(
        id=check_id, subject=subject, area="fixture", severity=severity, state=state,
        summary="fixture evidence", evidence={}, fix=None, checked_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_checks_response_has_the_h2_shape_and_counts(factory_admin, monkeypatch):
    now = datetime.now(UTC)
    cache = engine.CheckCache(60, now)
    cache.store([
        _result("a", "fail"), _result("b", "fail", severity="recommended"), _result("c", "warn"),
        _result("d", "unknown"), _result("e", "pass"), _result("f", "pass", subject="scope:1"),
    ], now)
    monkeypatch.setattr(engine, "check_cache", cache)
    monkeypatch.setattr(runner_module.installation_runner, "layout", None)
    body = (await factory_admin.get(PATH)).json()
    assert {"mode", "layout", "cache_state", "checked_at", "interval_seconds", "counts", "results"} <= body.keys()
    assert body["cache_state"] == "fresh" and body["interval_seconds"] == settings.installation_check_interval_seconds
    assert set(body["layout"]) == {"source", "path", "errors"}
    # A failing recommended check is a warning: only a required failure counts as failing.
    assert body["counts"] == {"required_failing": 1, "unknown": 1, "warn": 2, "pass": 2}
    assert len(body["results"]) == 6


@pytest.mark.asyncio
async def test_installation_settings_read_needs_an_admin(
    gated, factory_admin, user_store, monkeypatch, tmp_path,  # noqa: F811
):
    monkeypatch.setitem(Settings.model_config, "env_file", str(tmp_path / ".env"))
    monkeypatch.setattr(settings, "operator_token", EMERGENCY_KEY)
    await assert_only_an_admin(gated, user_store, "GET", SETTINGS_PATH)
    allowed = await factory_admin.get(SETTINGS_PATH)
    assert allowed.status_code == 200
    assert EMERGENCY_KEY not in allowed.text
    rows = {row["name"]: row for row in allowed.json()["rows"]}
    assert rows["operator_token"]["is_set"] and rows["operator_token"]["value"] is None
    assert allowed.json()["dotenv"] == "missing"

    # A value the controller would refuse is reported by field name only, with no restart advice.
    (tmp_path / ".env").write_text("port=oops-value-1234\n")
    refused = (await factory_admin.get(SETTINGS_PATH)).json()
    assert refused["dotenv"] == "invalid" and refused["invalid_fields"] == ["port"] and refused["restart_needed"] == 0
    assert "oops-value-1234" not in json.dumps(refused)
