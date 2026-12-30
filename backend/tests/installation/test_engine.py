import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from app.config import settings
from app.services.installation import checks, engine
from app.services.installation.layout import InstallationLayout, LayoutResult


@dataclass
class SampleCheck:
    id: str
    run: object
    modes: frozenset = frozenset({"quick_start", "dedicated"})
    area: str = "fixture"
    depends_on_fields: frozenset = frozenset()

    def severity(self, ctx):
        return "required"


@pytest.fixture
def context(tmp_path):
    layout = InstallationLayout(
        mode="quick_start", controller_user="controller", agent_user="agent", shared_group=None,
        install_root=tmp_path, state_dir=tmp_path, work_root=tmp_path,
        controller_unit=None, tmux_unit=None, wsl=False,
    )
    return engine.CheckContext(LayoutResult(layout, "derived", None, []),
                               settings, datetime.now(UTC), None, False)


def result(ctx, subject=None, state="pass"):
    return engine.CheckResult(id="sample", subject=subject, area="fixture", state=state,
                              severity="required", summary="checked", evidence={}, fix=None, checked_at=ctx.now)


def test_registered_ids_match_the_expected_set():
    ids = [row.id for row in checks.registered_checks()]
    assert len(ids) == len(set(ids)) == len(checks.EXPECTED_CHECK_IDS) == 46
    assert set(ids) == checks.EXPECTED_CHECK_IDS


@pytest.mark.asyncio
async def test_check_exception_is_unknown_without_message(context, caplog):
    async def fails(ctx):
        raise ValueError("s3cr3t-like")

    [row] = await engine._run_checks(context, [SampleCheck("sample", fails)])

    assert (row.state, row.severity, row.evidence) == ("unknown", "required", {"error": "ValueError"})
    assert "s3cr3t-like" not in row.model_dump_json()
    assert "s3cr3t-like" not in caplog.text


@pytest.mark.asyncio
async def test_check_timeout_is_unknown(context, monkeypatch):
    monkeypatch.setattr(engine, "CHECK_TIMEOUT_SECONDS", 0.01)

    async def hangs(ctx):
        await asyncio.Event().wait()

    [row] = await asyncio.wait_for(
        engine._run_checks(context, [SampleCheck("sample", hangs)]), timeout=1,
    )

    assert row.state == "unknown"
    assert row.evidence == {"error": "TimeoutError"}


@pytest.mark.asyncio
async def test_mode_filter_skips_other_mode_checks(context, monkeypatch):
    async def runs(ctx):
        return [result(ctx)]

    async def must_not_run(ctx):
        pytest.fail("A check outside the requested mode or ID was invoked")

    monkeypatch.setattr(checks, "_registry", {})
    engine.register(SampleCheck("sample", runs))
    engine.register(SampleCheck("dedicated", must_not_run, modes=frozenset({"dedicated"})))
    engine.register(SampleCheck("unselected", must_not_run))
    rows = await engine.run_checks(context, ids={"sample", "dedicated"})

    assert [row.id for row in rows] == ["sample"]


def test_stale_cache_results_are_unknown(context):
    cache = engine.CheckCache(10, context.now)
    cache.store([result(context)], context.now)
    stale = context.now + timedelta(seconds=21)

    assert cache.state(context.now) == "fresh"
    assert cache.results(context.now)[0].state == "pass"
    assert cache.state(stale) == "stale"
    [row] = cache.results(stale)
    assert (row.state, row.summary, row.checked_at) == ("unknown", "stale", context.now)


def test_never_populated_cache_state(context):
    cache = engine.CheckCache(10, context.now)

    assert cache.state(context.now + timedelta(seconds=19)) == "warming_up"
    assert cache.state(context.now + timedelta(seconds=20)) == "never_stored"
    assert cache.results(context.now + timedelta(seconds=20)) == []


def test_duplicate_check_id_rejected(monkeypatch):
    monkeypatch.setattr(checks, "_registry", {})
    check = SampleCheck("sample", None)
    assert engine.register(check) is check

    with pytest.raises(ValueError, match="Duplicate installation check"):
        engine.register(check)


@pytest.mark.asyncio
async def test_multiple_subjects_per_check(context):
    started = asyncio.Event()

    async def scoped(ctx):
        await started.wait()
        return [result(ctx, "scope:11"), result(ctx, "scope:12")]

    async def unscoped(ctx):
        started.set()
        return [result(ctx).model_copy(update={"id": "unscoped"})]

    rows = await asyncio.wait_for(
        engine._run_checks(context, [SampleCheck("sample", scoped), SampleCheck("unscoped", unscoped)]),
        timeout=1,
    )

    assert [(row.id, row.subject) for row in rows] == [
        ("sample", "scope:11"), ("sample", "scope:12"), ("unscoped", None),
    ]
