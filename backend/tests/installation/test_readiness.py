"""Shared installation advisories exercise the cache, route and doctor."""
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from app.api.v1.agent_teams import read_activation_readiness
from app.cli import doctor
from app.models.database import AgentTeamSlot
from app.services.installation import acknowledgements, checks, engine, layout, readiness
from tests.agent_teams.test_agent_team_api import (
    _bind_owner,
    _readiness_team,
    _team_database,
    no_real_process_boundaries,  # noqa: F401
)


@pytest.fixture
def team_repo_root():
    with TemporaryDirectory(dir=Path.home()) as directory:
        yield Path(directory)


def _result(check_id, state, now, subject=None):
    return engine.CheckResult(
        id=check_id, subject=subject, area=check_id.split(".")[0], severity="required",
        state=state, summary=f"fixture {check_id}", evidence={}, fix=None, checked_at=now,
    )


@pytest.mark.asyncio
async def test_activation_readiness_unchanged_when_would_block_fails(monkeypatch, team_repo_root):
    async with _team_database() as db:
        preset, scope, _ = await _readiness_team(db, monkeypatch, team_repo_root, "Installed", 1)
        await db.execute(text("UPDATE agent_team_presets SET leader_slot_id=:slot WHERE id=:preset"),
                         {"slot": preset.slots[0].id, "preset": preset.id})
        now = datetime.now(UTC)
        _bind_owner(db, preset, preset.slots[0].id, 601, 701, last_seen=now.replace(tzinfo=None))
        _bind_owner(db, preset, preset.slots[1].id, 602, 702, last_seen=now.replace(tzinfo=None))
        await db.commit()
        cache = engine.CheckCache(60, now)
        cache.store([_result("scope.ready_label", "fail", now, f"scope:{scope.id}")], now)
        monkeypatch.setattr(engine, "check_cache", cache)
        body = await read_activation_readiness(scope.id, None, db)

    assert body["status"] == "ready"
    assert body["blockers"] == []
    assert body["cache_state"] == "fresh"
    assert [row["code"] for row in body["would_block"] if row["state"] == "fail"] == ["scope.ready_label"]


@pytest.mark.asyncio
async def test_activation_readiness_early_return_has_additive_keys(monkeypatch, team_repo_root):
    async with _team_database() as db:
        preset, scope, repo = await _readiness_team(db, monkeypatch, team_repo_root, "Overflow", 1)
        db.add_all([
            AgentTeamSlot(preset_id=preset.id, position=position, display_name="Extra", provider="codex-cli",
                          repo_id="o/r", repo_path=str(repo), repo_name="r", enabled=False)
            for position in range(2, 67)
        ])
        await db.commit()
        now = datetime.now(UTC)
        cache = engine.CheckCache(60, now)
        cache.store([_result("resources.disk", "warn", now)], now)
        monkeypatch.setattr(engine, "check_cache", cache)
        body = await read_activation_readiness(scope.id, None, db)

    assert body["status"] == "blocked"
    assert [row["code"] for row in body["blockers"]] == ["readiness_context_limit"]
    assert body["cache_state"] == "fresh"
    assert "would_block" in body
    assert [(row["code"], row["acknowledged"]) for row in body["warnings"] if row["state"] == "warn"] == [
        ("resources.disk", False)]


@pytest.mark.asyncio
async def test_doctor_and_readiness_agree(monkeypatch, tmp_path):
    monkeypatch.setattr(layout, "DEDICATED_LAYOUT_PATH", tmp_path / "absent.toml")
    now = datetime.now(UTC)
    results = [
        _result("scope.ready_label", "fail", now, "scope:11"),
        _result("scope.ready_label", "pass", now, "scope:12"),
        _result("resources.disk", "warn", now),
        _result("users.operator_key_present", "fail", now),
    ]

    async def run(_ctx):
        return results

    definition = SimpleNamespace(
        id="fixture", modes=frozenset({"quick_start", "dedicated"}), area="fixture",
        depends_on_fields=frozenset(), severity=lambda _ctx: "required", run=run,
    )
    monkeypatch.setattr(checks, "EXPECTED_CHECK_IDS", frozenset())
    cache = engine.CheckCache(60, now)
    cache.store(results, now)
    monkeypatch.setattr(engine, "check_cache", cache)
    report, status = await doctor._run_doctor([definition], scope=11)
    assert status == 1
    assert report["readiness"] == readiness.cached_readiness(11, now=now)


@pytest.mark.asyncio
async def test_doctor_and_readiness_agree_with_an_acknowledgement(monkeypatch, tmp_path):
    # #2073 (H3): the doctor reads the same acknowledgements as activation readiness, so a held one shows in both.
    monkeypatch.setattr(layout, "DEDICATED_LAYOUT_PATH", tmp_path / "absent.toml")
    now = datetime.now(UTC)
    results = [_result("resources.disk", "warn", now), _result("users.operator_key_present", "fail", now)]
    held = {"resources.disk": acknowledgements.Acknowledgement(
        code="resources.disk", fingerprint=acknowledgements.current_fingerprint(results[0]), reason="Accepted.",
        acknowledged_at=now.replace(tzinfo=None), acknowledged_by="director")}

    async def run(_ctx):
        return results

    async def load(_session, scope_id):
        assert scope_id == 11
        return held

    definition = SimpleNamespace(
        id="fixture", modes=frozenset({"quick_start", "dedicated"}), area="fixture",
        depends_on_fields=frozenset(), severity=lambda _ctx: "required", run=run,
    )
    monkeypatch.setattr(checks, "EXPECTED_CHECK_IDS", frozenset())
    monkeypatch.setattr(acknowledgements, "load_acknowledgements", load)
    cache = engine.CheckCache(60, now)
    cache.store(results, now)
    monkeypatch.setattr(engine, "check_cache", cache)
    report, _status = await doctor._run_doctor([definition], scope=11)
    assert report["readiness"] == readiness.cached_readiness(11, now=now, acknowledgements=held)
    assert {row["code"]: row for row in report["readiness"]["warnings"]}["resources.disk"]["acknowledged"] is True


@pytest.mark.parametrize(("updated", "expected"), [(True, "stale"), (False, "never_stored")])
def test_readiness_shows_unknown_when_cache_stale(monkeypatch, updated, expected):
    now = datetime.now(UTC)
    cache = engine.CheckCache(60, now)
    if updated:
        cache.store([_result("github.ci_on_base", "pass", now, "scope:11")], now)
    monkeypatch.setattr(engine, "check_cache", cache)
    report = readiness.cached_readiness(11, now=now + timedelta(seconds=121))

    assert report["cache_state"] == expected
    assert report["would_block"] and report["warnings"]
    assert {row["state"] for row in report["would_block"] + report["warnings"]} == {"unknown"}


def test_readiness_global_checks_and_unknown_fallback_never_borrow_another_scope():
    now = datetime.now(UTC)
    rows = [
        _result("users.operator_key_present", "fail", now),
        _result("services.backup_age", "warn", now),
        _result("resources.memory", "warn", now),
        _result("resources.disk", "warn", now),
        _result("scope.ready_label", "pass", now, "scope:11"),
        _result("scope.ready_label", "fail", now, "scope:12"),
        _result("scope.ready_label", "unknown", now),
        _result("scope.lane_labels", "unknown", now),
        _result("scope.usable_workspace", "fail", now),
    ]
    blocks = {row["code"]: row for row in readiness.would_block(11, rows)}
    disk = next(row for row in rows if row.id == "resources.disk")
    held = {"resources.disk": acknowledgements.Acknowledgement(
        code="resources.disk", fingerprint=acknowledgements.current_fingerprint(disk), reason="Accepted.",
        acknowledged_at=now.replace(tzinfo=None), acknowledged_by="director")}
    warnings = {row["code"]: row for row in readiness.readiness_warnings(11, rows, held)}
    assert "scope.ready_label" not in blocks
    assert blocks["scope.lane_labels"]["state"] == "unknown"
    assert blocks["scope.lane_labels"]["summary"] == "fixture scope.lane_labels"
    assert blocks["scope.usable_workspace"]["state"] == "unknown"
    assert blocks["users.operator_key_present"]["state"] == "fail"
    assert all(warnings[code]["state"] == "warn" for code in ("services.backup_age", "resources.memory", "resources.disk"))
    assert warnings["resources.disk"]["acknowledged"] is True
    assert warnings["resources.memory"]["acknowledged"] is False
