"""IH-3 health readers and periodic lifecycle, with synthetic probe evidence."""
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app import main
from app.api.v1.operations import list_operations_findings
from app.api.v1.router import health_check
from app.config import settings
from app.models.database import MailMessage
from app.services.installation import engine
from app.services.installation import runner as runner_module
from app.services.installation.layout import InstallationLayout, LayoutResult
from tests.test_operations_health import ops  # noqa: F401
from tests.test_test_instance import startup_calls  # noqa: F401


@pytest_asyncio.fixture
async def installation_health(ops, monkeypatch, tmp_path):
    start = datetime(2026, 12, 6, tzinfo=UTC)
    cache = engine.CheckCache(60, start)
    installation = runner_module.InstallationRunner()
    scenario = SimpleNamespace(now=start, source="file", state="fail", error=None)
    layout = InstallationLayout(
        mode="quick_start", controller_user="controller", agent_user="agent",
        shared_group=None, install_root=tmp_path, state_dir=tmp_path / "state",
        work_root=tmp_path / "work", controller_unit=None, tmux_unit=None, wsl=False,
    )

    def load():
        return LayoutResult(layout, scenario.source, tmp_path / "layout.toml", [])

    async def checks(ctx):
        if scenario.error is not None:
            raise scenario.error
        return [engine.CheckResult(
            id="scope.ready_label", subject="scope:7", area="scope", severity="required",
            state=scenario.state, summary="installation probe fixture",
            evidence={"fixture": "private-evidence-fixture"}, fix=None, checked_at=ctx.now,
        )]

    monkeypatch.setattr(settings, "test_instance", False)
    monkeypatch.setattr(settings, "installation_check_interval_seconds", 60)
    monkeypatch.setattr(engine, "check_cache", cache)
    monkeypatch.setattr(runner_module, "installation_runner", installation)
    monkeypatch.setattr(runner_module, "load_layout", load)
    monkeypatch.setattr(runner_module, "run_checks", checks)
    monkeypatch.setattr(runner_module, "utc_now", lambda: scenario.now)
    monkeypatch.setattr(ops.service, "_session", ops.maker)
    return scenario, installation


async def _public_health(ops):
    root, api = await main.health(), await health_check()
    async with ops.maker() as db:
        findings = await list_operations_findings(limit=20, db=db)
    assert root["status"] == "running"
    assert api["status"] == "ok"
    assert root.get("reasons", []) == api["reasons"] == findings.reasons
    return findings


@pytest.mark.asyncio
async def test_failed_required_check_degrades_health_and_opens_unscoped_finding(ops, installation_health, caplog):
    _, runner = installation_health
    await runner.refresh()

    result = await _public_health(ops)
    assert result.health == "degraded"
    assert result.reasons == ["installation_check_failed"]
    [finding] = result.findings
    assert (finding.subject, finding.scope_id, finding.status) == ("scope.ready_label@scope:7", None, "open")
    assert finding.notified_at is None
    async with ops.maker() as db:
        assert await db.scalar(select(func.count()).select_from(MailMessage)) == 0
    assert "private-evidence-fixture" not in result.model_dump_json()
    assert "private-evidence-fixture" not in caplog.text


@pytest.mark.asyncio
async def test_passing_again_resolves_finding(ops, installation_health):
    scenario, runner = installation_health
    await runner.refresh()
    scenario.state = "pass"
    await runner.refresh()
    result = await _public_health(ops)
    assert result.health == "ok"
    assert result.reasons == []
    [finding] = result.findings
    assert finding.status == "resolved"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["pass", "unknown"], ids=["stale", "fresh-unknown"])
async def test_stale_cache_degrades_health_as_unknown(ops, installation_health, state):
    scenario, runner = installation_health
    scenario.state = state
    await runner.refresh()
    if state == "pass":
        scenario.now += timedelta(seconds=121)
    result = await _public_health(ops)
    assert result.health == "degraded"
    assert result.reasons == ["installation_checks_unknown"]
    assert result.findings == []


@pytest.mark.asyncio
async def test_never_populated_cache_is_unknown(ops, installation_health, caplog):
    scenario, runner = installation_health
    scenario.error = RuntimeError("private-bootstrap-fixture")
    assert await runner.refresh() is None
    assert (await _public_health(ops)).reasons == []
    scenario.now += timedelta(seconds=120)
    assert (await _public_health(ops)).reasons == ["installation_checks_unknown"]
    assert "private-bootstrap-fixture" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("test_instance", [False, True])
async def test_derived_layout_never_affects_health(ops, installation_health, monkeypatch, test_instance):
    scenario, runner = installation_health
    await runner.refresh()
    assert (await _public_health(ops)).reasons == ["installation_check_failed"]
    if test_instance:
        monkeypatch.setattr(settings, "test_instance", True)
    else:
        scenario.source = "derived"
        await runner.refresh()
    result = await _public_health(ops)
    assert result.health == "ok"
    assert result.reasons == []
    assert not result.findings


@pytest.mark.asyncio
@pytest.mark.parametrize("test_instance", [True, False])
async def test_runner_not_started_on_test_instance(monkeypatch, startup_calls, test_instance):
    monkeypatch.setattr(settings, "test_instance", test_instance)
    called = []

    @asynccontextmanager
    async def recorder():
        called.append("start")
        try:
            yield
        finally:
            called.append("stop")

    monkeypatch.setattr(main, "installation_runner_lifespan", recorder, raising=False)
    async with main.lifespan(main.app):
        assert called == ([] if test_instance else ["start"])
    assert called == ([] if test_instance else ["start", "stop"])
