"""IH-3 health readers and periodic lifecycle, with synthetic probe evidence."""
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app import main
from app.api.v1.operations import OperationsFindingsResponse
from app.config import settings
from app.models.database import MailMessage
from app.services.installation import engine, layout as layout_module, readiness
from app.services.installation import runner as runner_module
from app.services.installation.layout import InstallationLayout, LayoutResult
from app.services.operations_health_service import operations_health_service
from tests.auth_clients import admin, anonymous, gated_app, member
from tests.test_operations_health import ops  # noqa: F401
from tests.test_test_instance import startup_calls  # noqa: F401


@pytest_asyncio.fixture
async def installation_health(ops, monkeypatch, tmp_path):
    start = datetime(2026, 12, 6, tzinfo=UTC)
    cache = engine.CheckCache(60, start)
    installation = runner_module.InstallationRunner()
    scenario = SimpleNamespace(
        now=start, source="file", state="fail", subject="scope:7", error=None, layout_error=None,
        default_layout=tmp_path / "layout.toml", work_root=tmp_path / "work",
        severity="required", observation={},
    )
    layout = InstallationLayout(
        mode="quick_start", controller_user="controller", agent_user="agent",
        shared_group=None, install_root=tmp_path, state_dir=tmp_path / "state",
        work_root=tmp_path / "work", controller_unit=None, tmux_unit=None, wsl=False,
    )

    def load():
        if scenario.layout_error is not None:
            raise scenario.layout_error
        return LayoutResult(layout.model_copy(update={"work_root": scenario.work_root}),
                            scenario.source, scenario.default_layout, [])

    async def checks(ctx):
        if scenario.error is not None:
            raise scenario.error
        if scenario.state is None:
            return []
        return [engine.CheckResult(
            id="scope.ready_label", subject=scenario.subject, area="scope", severity=scenario.severity,
            state=scenario.state, summary="installation probe fixture",
            evidence={"fixture": "private-evidence-fixture", **scenario.observation}, fix=None, checked_at=ctx.now,
        )]

    monkeypatch.setattr(settings, "test_instance", False)
    monkeypatch.setattr(settings, "installation_check_interval_seconds", 60)
    monkeypatch.setattr(settings, "installation_layout_path", "")
    monkeypatch.setattr(layout_module, "DEDICATED_LAYOUT_PATH", scenario.default_layout)
    monkeypatch.setattr(engine, "check_cache", cache)
    monkeypatch.setattr(runner_module, "installation_runner", installation)
    monkeypatch.setattr(runner_module, "load_layout", load)
    monkeypatch.setattr(runner_module, "run_checks", checks)
    monkeypatch.setattr(runner_module, "utc_now", lambda: scenario.now)
    return scenario, installation


async def _health(ops):
    """What a member reads. Without signing in, ``/health`` tells only that the factory runs."""
    with gated_app(ops.maker) as app:
        async with ops.maker() as db, member(app, db) as person, anonymous(app) as nobody:
            root = await nobody.get("/health")
            api = await person.get("/api/v1/health")
            findings = await person.get("/api/v1/health/findings", params={"limit": 20})
    assert (root.status_code, api.status_code, findings.status_code) == (200, 200, 200)
    assert root.json()["status"] == "running"
    assert root.json().keys() == {"status"} | ({"test_instance"} if settings.test_instance else set())
    result = OperationsFindingsResponse.model_validate(findings.json())
    assert api.json()["status"] == "ok"
    assert (api.json()["health"], api.json()["reasons"]) == (result.health, result.reasons)
    return result


async def _installation_check(ops):
    """The one check result that an admin reads."""
    with gated_app(ops.maker) as app:
        async with ops.maker() as db, admin(app, db) as caller:
            response = await caller.get("/api/v1/installation/checks")
    assert response.status_code == 200
    [result] = response.json()["results"]
    return result


@pytest.mark.asyncio
async def test_failed_required_check_degrades_health_and_opens_unscoped_finding(ops, installation_health, caplog):
    _, runner = installation_health
    await runner.refresh()
    await runner.refresh()

    result = await _health(ops)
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
async def test_health_keeps_failed_check_when_finding_cannot_be_written(ops, installation_health, monkeypatch):
    scenario, runner = installation_health
    scenario.state = "pass"
    await runner.refresh()
    assert (await _health(ops)).health == "ok"

    async def unavailable(*_args, **_kwargs):
        raise OSError("fixture finding store is read-only")

    with monkeypatch.context() as patch:
        patch.setattr(operations_health_service, "_open", unavailable)
        scenario.state = "fail"
        await runner.refresh()
        result = await _health(ops)
        assert result.health == "degraded"
        assert result.reasons == ["installation_check_failed"]
        assert result.open_findings == 0
        assert result.findings == []

    await runner.refresh()
    result = await _health(ops)
    assert result.reasons == ["installation_check_failed"]
    assert result.open_findings == 1
    assert [row.status for row in result.findings] == ["open"]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["pass", None], ids=["pass", "subject-gone"])
async def test_passing_again_resolves_finding(ops, installation_health, state):
    scenario, runner = installation_health
    await runner.refresh()
    scenario.state = state
    await runner.refresh()
    result = await _health(ops)
    assert result.health == "ok"
    assert result.reasons == []
    [finding] = result.findings
    assert finding.status == "resolved"


@pytest.mark.asyncio
@pytest.mark.parametrize(("state", "severity", "observation"), [
    ("warn", "required", {}), ("fail", "recommended", {}),
    ("unknown", "required", {"observation": "not_measurable"}),
], ids=["warning", "recommended-failure", "not-measurable"])
async def test_outcome_outside_required_failure_resolves_finding(ops, installation_health, state, severity, observation):
    scenario, runner = installation_health
    await runner.refresh()

    scenario.state, scenario.severity, scenario.observation = state, severity, observation
    await runner.refresh()
    result = await _health(ops)
    assert result.health == "ok"
    assert result.reasons == []
    assert [row.status for row in result.findings] == ["resolved"]


@pytest.mark.asyncio
async def test_not_measurable_result_degrades_only_after_cache_expires(ops, installation_health):
    scenario, runner = installation_health
    scenario.state = "unknown"
    scenario.observation = {"observation": "not_measurable"}
    await runner.refresh()

    assert (await _health(ops)).health == "ok"
    scenario.now += timedelta(seconds=121)
    assert (await _health(ops)).reasons == ["installation_checks_unknown"]


@pytest.mark.asyncio
@pytest.mark.parametrize("subject", ["scope:7", None], ids=["scope-unknown", "check-unknown"])
async def test_unknown_evidence_keeps_the_last_confirmed_finding(ops, installation_health, subject):
    scenario, runner = installation_health
    await runner.refresh()
    scenario.state = "unknown"
    scenario.subject = subject
    await runner.refresh()

    result = await _health(ops)
    assert result.health == "degraded"
    assert result.reasons == ["installation_check_failed", "installation_checks_unknown"]
    [finding] = result.findings
    assert (finding.subject, finding.status) == ("scope.ready_label@scope:7", "open")


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["pass", "unknown"], ids=["stale", "fresh-unknown"])
async def test_stale_cache_degrades_health_as_unknown(ops, installation_health, state):
    scenario, runner = installation_health
    scenario.state = state
    await runner.refresh()
    if state == "pass":
        scenario.now += timedelta(seconds=121)
    result = await _health(ops)
    assert result.health == "degraded"
    assert result.reasons == ["installation_checks_unknown"]
    assert result.findings == []


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [True, False], ids=["changed-layout", "same-layout"])
async def test_failed_refresh_only_invalidates_evidence_for_a_changed_layout(ops, installation_health, changed):
    scenario, runner = installation_health
    scenario.now = datetime.now(UTC)
    scenario.state = "pass"
    await runner.refresh()
    if changed:
        scenario.work_root = scenario.work_root / "next"
    scenario.error = RuntimeError("fixture check failure")
    assert await runner.refresh() is None

    result = await _installation_check(ops)
    advisory = readiness.cached_readiness(7, now=scenario.now)
    ready_label = [row["state"] for row in advisory["would_block"] if row["code"] == "scope.ready_label"]
    if changed:
        assert result["state"] == "unknown"
        assert result["evidence"] == {} and result["fix"] is None
        assert advisory["cache_state"] == "stale"
        assert ready_label == ["unknown"]
        assert (await _health(ops)).reasons == ["installation_checks_unknown"]
    else:
        assert result["state"] == "pass"
        assert advisory["cache_state"] == "fresh"
        assert ready_label == []
        assert (await _health(ops)).reasons == []

    scenario.error = None
    await runner.refresh()
    result = await _installation_check(ops)
    assert result["state"] == "pass"
    assert readiness.cached_readiness(7, now=scenario.now)["cache_state"] == "fresh"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["checks", "configured-layout", "default-layout", "derived-layout"])
async def test_never_populated_cache_is_unknown(ops, installation_health, caplog, monkeypatch, failure):
    scenario, runner = installation_health
    if failure == "checks":
        scenario.error = RuntimeError("private-bootstrap-fixture")
    else:
        scenario.layout_error = OSError("private-bootstrap-fixture")
        if failure == "configured-layout":
            monkeypatch.setattr(settings, "installation_layout_path", str(scenario.default_layout))
        elif failure == "default-layout":
            scenario.default_layout.touch()
    assert await runner.refresh() is None
    assert (await _health(ops)).reasons == []
    scenario.now += timedelta(seconds=120)
    expected = [] if failure == "derived-layout" else ["installation_checks_unknown"]
    assert (await _health(ops)).reasons == expected
    assert "private-bootstrap-fixture" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("test_instance", [False, True])
async def test_derived_layout_never_affects_health(ops, installation_health, monkeypatch, test_instance):
    scenario, runner = installation_health
    await runner.refresh()
    assert (await _health(ops)).reasons == ["installation_check_failed"]
    if test_instance:
        monkeypatch.setattr(settings, "test_instance", True)
    else:
        scenario.source = "derived"
        await runner.refresh()
    result = await _health(ops)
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
