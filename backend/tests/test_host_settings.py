"""Admin host policy and report, including actual authorization and persistence."""
import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import delete, insert, select, update

from app.config import Settings, settings
from app.models.database import (AgentTeamPreset, FactoryAuditEvent, FactoryUser, HostGap, HostGapTeam, HostHold,
                                 HostHoldException, HostLevel, HostReading, UserSession)
from app.services.instance_identity import read_factory_instance_id
from app.services.user_sessions import USER_SESSION_HEADER, create_session
from tests.auth_clients import admin, anonymous, director, emergency_key, gated_app, local_person, member
from tests.test_host_levels import CRITICAL, NOW, clock, disk  # noqa: F401
from tests.users.test_users_api import user_store  # noqa: F401

pytestmark = pytest.mark.asyncio
HOST = "/api/v1/health/host"
POLICY = HOST + "/settings"


@pytest.fixture(autouse=True)
def isolated_policy(monkeypatch):
    from app.services import host_settings

    monkeypatch.setattr(host_settings, "_overrides", {})
    monkeypatch.setattr(settings, "github_min_available_memory_mb", 3456)
    monkeypatch.setattr(settings, "host_monitoring", Settings(_env_file=None).host_monitoring)


async def test_host_settings_precedence_and_audit(user_store, monkeypatch, real_startup):
    from app.services import host_settings
    from app.services.host_disks import Disk, FolderDisk
    from app.services.host_reader import host_reader
    from app.services.host_reader_process import DiskReading

    folders = (FolderDisk("data", Path("/factory/data"), "8:1", "ext4", None),
               FolderDisk("added", Path("/extra"), "8:1", "ext4", None))
    monkeypatch.setattr(host_reader, "readings", lambda: (DiskReading(Disk("8:1", "ext4", folders, True), None),))
    monkeypatch.setenv("HOST_MONITORING", '{"free_warning_gib": 30, "hold_memory": false}')
    monkeypatch.setattr(settings, "host_monitoring", Settings(_env_file=None).host_monitoring)
    assert host_settings.current().memory_min_mb == 3456
    assert host_settings.current().free_warning_gib == 30
    assert host_settings.current().free_critical_gib == 5
    assert not host_settings.current().hold_memory
    with gated_app(user_store) as app:
        async with user_store() as db, admin(app, db) as caller:
            reply = await caller.patch(POLICY, json={"memory_min_mb": 4567, "free_warning_gib": 40})
            assert reply.status_code == 200
            body = reply.json()
            assert body["memory_min_mb"] == 4567 and body["free_warning_gib"] == 40
            assert body["default_limits"]["memory_min_mb"] == 3456
            assert body["default_limits"]["free_warning_gib"] == 30
            assert not body["default_limits"]["hold_memory"]
            assert body["automatic_folders"] == [{"role": "data", "path": "/factory/data"}]
            assert reply.headers["etag"] == body["policy_revision"]
            assert not body["hold_memory"]
            assert (await caller.get(POLICY)).json() == body
    assert host_settings.current().memory_min_mb == 4567
    monkeypatch.setattr(host_settings, "_overrides", {})
    async with user_store() as db:
        await host_settings.load(db)
        facts = list(await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "host_setting_changed")))
    assert host_settings.current().memory_min_mb == 4567
    assert {fact.after_values["host_setting"] for fact in facts} == {"memory_min_mb", "free_warning_gib"}
    assert {fact.after_values["host_setting_value"] for fact in facts} == {4567, 40}


async def test_host_settings_rejects_stale_admin_save_without_audit_or_overwrite(user_store):
    with gated_app(user_store) as app:
        async with user_store() as db, admin(app, db) as first, admin(app, db) as second:
            before = (await first.get(POLICY)).json()
            assert (await second.get(POLICY)).json()["policy_revision"] == before["policy_revision"]
            headers = {"If-Match": before["policy_revision"]}
            one, two = await asyncio.gather(
                first.patch(POLICY, json={"free_warning_gib": 30}, headers=headers),
                second.patch(POLICY, json={"memory_min_mb": 5000}, headers=headers),
            )
            assert sorted([one.status_code, two.status_code]) == [200, 409]
            fresh = (await second.get(POLICY)).json()
            assert fresh["policy_revision"] != before["policy_revision"]
            if one.status_code == 200:
                assert fresh["free_warning_gib"] == 30 and fresh["memory_min_mb"] == 3456
                retry = {"memory_min_mb": 5000}
            else:
                assert fresh["free_warning_gib"] == 20 and fresh["memory_min_mb"] == 5000
                retry = {"free_warning_gib": 30}
            accepted = await second.patch(POLICY, json=retry, headers={"If-Match": fresh["policy_revision"]})
            assert accepted.status_code == 200
            assert accepted.json()["free_warning_gib"] == 30 and accepted.json()["memory_min_mb"] == 5000
    async with user_store() as db:
        facts = list(await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "host_setting_changed")))
    assert len(facts) == 2


async def test_host_settings_rejects_invalid_values_and_folders(user_store, tmp_path):
    folder = tmp_path / "valid"
    folder.mkdir()
    link = tmp_path / "link"
    link.symlink_to(folder)
    child = folder / "child"
    child.mkdir()
    with gated_app(user_store) as app:
        async with user_store() as db, admin(app, db) as caller:
            before = (await caller.get(POLICY)).json()
            for patch in ({"free_critical_percent": 99}, {"free_critical_percent": 10}, {"memory_min_mb": -1}, {"hold_memory": 1},
                          {"free_warning_gib": "30"}, {"made_up": True}, {"windows_drive": "CD"},
                          {"windows_drive": "c"}, {"windows_drive": 3}):
                assert (await caller.patch(POLICY, json=patch)).status_code == 422
            for paths in (["relative"], [str(link)], [str(link / "child")], [str(tmp_path / "missing")],
                          [str(tmp_path / str(i)) for i in range(11)]):
                refused = await caller.patch(POLICY, json={"added_folders": paths})
                assert refused.status_code == 422 and refused.json()["detail"] == "cannot be read"
            assert (await caller.get(POLICY)).json() == before
            assert (await caller.patch(POLICY, json={"added_folders": [str(folder)]})).status_code == 200
    async with user_store() as db:
        facts = list(await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "host_setting_changed")))
    assert len(facts) == 1 and facts[0].after_values["host_setting"] == "added_folders"
    assert str(folder) not in str(facts[0].after_values)
    with gated_app(user_store) as app:
        async with user_store() as db, admin(app, db) as caller:
            for letter in ("D", "", "D", None):  # an empty value returns to the question to Windows
                reply = await caller.patch(POLICY, json={"windows_drive": letter})
                assert (reply.status_code, reply.json()["windows_drive"]) == (200, letter)


@pytest.mark.parametrize("legacy_signin", [None, "false"])
async def test_host_settings_admin_routes(user_store, monkeypatch, legacy_signin):
    monkeypatch.setattr(settings, "signin_required", legacy_signin)  # retired; cannot relax admin gate
    with gated_app(user_store) as app:
        async with user_store() as db, member(app, db) as person, anonymous(app) as nobody, admin(app, db) as operator:
            for method, url in (("GET", HOST), ("GET", POLICY), ("PATCH", POLICY)):
                assert (await person.request(method, url, json={})).status_code == 403
                assert (await nobody.request(method, url, json={})).status_code == 401
                allowed = await operator.request(method, url, json={})
                assert allowed.status_code == 200 and allowed.headers["Cache-Control"] == "no-store"


async def test_host_report_factory_isolation(user_store, monkeypatch):
    from app.services.host_disks import Disk, FolderDisk
    from app.services.host_reader import host_reader
    from app.services.host_reader_process import DiskReading

    unknown = DiskReading(Disk(None, None, (FolderDisk("added", Path("/example"), None, None,
                                                       "agents_see_differently"),), False), None)
    monkeypatch.setattr(host_reader, "readings", lambda: (unknown,))
    now = datetime.now().replace(tzinfo=None)
    async with user_store.begin() as db:
        factory = await read_factory_instance_id(db)
        for identity, source in ((factory, "visible"), (uuid4(), "other-factory")):
            db.add_all([HostReading(factory_id=identity, source_key=source, kind="disk", observed_at=now,
                                    values={"free_bytes": 20}),
                        HostLevel(factory_id=identity, source_key=source, reason="free_space", level="critical",
                                  started_at=now),
                        HostHold(factory_id=identity, disk_key=source, reason="free_space", started_at=now,
                                 last_read_at=now),
                        HostGap(factory_id=identity, kind="sleep", started_at=now, ended_at=now)])
    with gated_app(user_store) as app:
        async with user_store() as db, admin(app, db) as caller:
            reply = await caller.get(HOST)
    assert reply.status_code == 200 and "other-factory" not in reply.text
    body = reply.json()
    assert [row["source_key"] for row in body["readings"]] == ["visible"]
    assert len(body["levels"]) == len(body["holds"]) == len(body["gaps"]) == 1
    assert body["current_readings"][0]["error"] == "cannot be read"
    assert "agents_see_differently" not in reply.text


async def _report(user_store):
    with gated_app(user_store) as app:
        async with user_store() as db, admin(app, db) as caller:
            reply = await caller.get(HOST)
    assert reply.status_code == 200
    return reply.json()


async def test_host_report_of_48_hours_is_small_and_keeps_newest_and_extreme_values(user_store):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with user_store.begin() as db:
        factory = await read_factory_instance_id(db)
        rows = []
        for minute in range(2880):
            at = {"factory_id": factory, "observed_at": now - timedelta(minutes=2879 - minute)}
            for disk in range(5):
                # Free space only grows, so the newest sample of a half hour is never its least free one.
                values = {"free_bytes": 1 if (disk, minute) == (0, 100) else 10**10 + minute, "main": disk == 0,
                          "folders": [["workspace", f"/w/{disk}/{folder}"] for folder in range(8)]}
                if disk == 1 and 300 <= minute < 390 or disk == 3 and minute % 10 == 5:
                    values = None
                rows.append(at | {"source_key": f"disk{disk}", "kind": "disk", "values": values})
            rows.extend(at | {"source_key": kind, "kind": kind, "values": {
                "free_bytes": 1 if minute == 400 else 50 + minute}} for kind in ("memory", "swap", "shm"))
            rows.append(at | {"source_key": "pressure:io", "kind": "pressure",
                              "values": {"some": {"avg60": 90.0 if minute == 500 else 1.0}}})
            rows.append(at | {"source_key": "controller", "kind": "response", "values": {
                "requests": 1, "p95_ms": 9000.0 if minute == 200 else 10.0, "max_ms": 20.0, "loop_delay_max_ms": None}})
            rows.append(at | {"source_key": "agent-mail", "kind": "mail_call_counts",
                              "values": {"calls": 2, "timeouts": 1}})
        await db.execute(insert(HostReading), rows)
    body = await _report(user_store)
    points = body["readings"]
    assert body["step_seconds"] == 1800 and len(points) <= 11 * 97
    assert max(Counter((point["source_key"], point["kind"]) for point in points).values()) <= 97
    assert body["left_out"]["readings"] == len(rows) - len(points)
    assert body["left_out"]["series"] == body["left_out"]["folders"] == 0
    series = {key: [p for p in points if p["source_key"] == key] for key in {row["source_key"] for row in rows}}
    for disk in range(5):
        [latest] = [point["latest"] for point in series[f"disk{disk}"] if "latest" in point]
        assert latest["values"]["free_bytes"] == 10**10 + 2879
        assert latest["values"]["folders"] == [["workspace", f"/w/{disk}/{folder}"] for folder in range(8)]
    assert min(point["values"]["free_bytes"] for point in series["disk0"]) == 1
    for kind in ("memory", "swap", "shm"):
        assert min(point["values"]["free_bytes"] for point in series[kind]) == 1
        [latest] = [point["latest"] for point in series[kind] if "latest" in point]
        assert latest["values"] == {"free_bytes": 50 + 2879}
    assert max(point["values"]["some"]["avg60"] for point in series["pressure:io"]) == 90.0
    unreadable = [point for point in series["disk1"] if point["values"] is None]
    assert 2 <= len(unreadable) <= 3 and all(point["error"] == "cannot be read" for point in unreadable)
    assert all(point["values"] for point in series["disk3"])  # one failed reading does not hide the others
    response = [point["values"] for point in series["controller"]]
    assert max(point["max_minute_p95_ms"] for point in response) == 9000.0
    assert sum(point["requests"] for point in response) == 2880
    assert {point["loop_delay_max_ms"] for point in response} == {None}
    assert sum(point["values"]["calls"] for point in series["agent-mail"]) == 5760
    assert sum(point["samples"] for point in series["agent-mail"]) == 2880


async def test_host_report_caps_every_list_and_counts_what_it_leaves_out(user_store, monkeypatch):
    from app.services.host_disks import Disk, FolderDisk
    from app.services.host_levels import Holds, Level, host_levels
    from app.services.host_reader import host_reader
    from app.services.host_reader_process import DiskReading

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    ago = lambda minutes: now - timedelta(minutes=minutes)  # noqa: E731
    async with user_store.begin() as db:
        factory = await read_factory_instance_id(db)
        own = {"factory_id": factory}
        # The main disk and the two other sources are the oldest: only their priority keeps them.
        for source, kind in (("controller", "response"), ("agent-mail", "mail_call_counts")):
            db.add(HostReading(**own, source_key=source, kind=kind, observed_at=ago(100), values={}))
        db.add(HostReading(**own, source_key="older", kind="disk", observed_at=ago(49 * 60), values={}))
        # A clock that was set back: times in the future, stored before the newest reading of d39.
        db.add_all(HostReading(**own, source_key="controller", kind="response", observed_at=ago(-30 * number),
                               values={}) for number in range(1, 101))
        db.add(HostReading(**own, source_key="d39", kind="disk", observed_at=ago(-60), values={"free_bytes": 7}))
        for disk in range(40):
            folders = [["added", f"/f/{number}"] for number in range(250 if disk == 39 else 0)]
            db.add(HostReading(**own, source_key=f"d{disk:02}", kind="disk", observed_at=ago(40 - disk),
                               values={"free_bytes": 1, "main": disk == 0, "folders": folders}))
        for number in range(205):
            db.add(HostLevel(**own, source_key=f"l{number}", reason="free_space", started_at=ago(number + 1),
                             level="warning" if number < 203 else "critical"))
            db.add(HostHold(**own, disk_key=f"h{number}", reason="free_space", started_at=now, last_read_at=now))
            db.add(HostHoldException(**own, disk_key=f"e{number}", reason="free_space", granted_at=ago(number),
                                     expires_at=ago(-60 if number == 204 else 1)))
        teams = [AgentTeamPreset(name=f"team{number}") for number in range(201)]
        gaps = [HostGap(**own, kind="sleep", started_at=ago(1), ended_at=now) for _ in range(60)]
        db.add_all(teams + gaps)
        await db.flush()
        db.add_all(HostGapTeam(gap_id=gap.id, preset_id=team.id, elapsed=1.0, seen={})
                   for gap in gaps[-3:] for team in teams)
    unknown = [DiskReading(Disk(f"c{number}", "ext4", tuple(
        FolderDisk("added", Path(f"/c/{number}/{folder}"), None, None, None) for folder in range(10)),
        number == 34), None) for number in range(35)]
    monkeypatch.setattr(host_reader, "readings", lambda: tuple(unknown))
    monkeypatch.setattr(host_levels, "levels", lambda: {
        (f"m{number}", "free_space"): Level("critical" if number == 204 else "warning", ago(number), uuid4(), None)
        for number in range(205)})
    monkeypatch.setattr(host_levels, "holds", lambda: Holds(False, frozenset(
        (f"k{number}", "free_space") for number in range(205))))
    body = await _report(user_store)
    sources = {point["source_key"] for point in body["readings"]}
    assert len(sources) == 32 and {"controller", "agent-mail", "d00", "d39"} <= sources and "d01" not in sources
    assert sum(point["source_key"] == "controller" for point in body["readings"]) == 97
    assert sum(len(point.get("latest", {}).get("values", {}).get("folders", [])) for point in body["readings"]) == 200
    assert len(body["current_readings"]) == 32 and body["current_readings"][0]["source_key"] == "c34"
    assert sum(len(row["folders"]) for row in body["current_readings"]) == 200
    lists = {"levels": 200, "holds": 200, "exceptions": 200, "current_levels": 200, "gaps": 50, "gap_teams": 500}
    assert {name: len(body[name]) for name in lists} == lists
    assert len(body["current_holds"]["held"]) == 200
    assert [row["level"] for row in body["levels"][:3]] == ["critical", "critical", "warning"]
    assert body["current_levels"][0]["source_key"] == "m204" and body["exceptions"][0]["disk_key"] == "e204"
    assert max(Counter(row["gap_id"] for row in body["gap_teams"]).values()) == 200
    assert min(row["id"] for row in body["gaps"]) == gaps[10].id
    assert body["left_out"] == {
        "readings": 14, "series": 10, "folders": 50, "current_readings": 3, "current_folders": 120,
        "current_levels": 5, "current_holds": 5, "levels": 5, "holds": 5, "exceptions": 5, "gaps": 10,
        "gap_teams": 103, "waiting_teams": 0}  # no restart of the computer among these gaps


async def test_the_report_counts_the_teams_that_wait_after_a_restart_and_that_it_leaves_out(user_store, monkeypatch):
    from app.api.v1 import operations

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with user_store.begin() as db:
        own = {"factory_id": await read_factory_instance_id(db)}
        shown, hidden, idle = (AgentTeamPreset(name=name, autonomy_enabled=name != "idle")
                               for name in ("shown", "hidden", "idle"))
        gap = HostGap(**own, kind="computer", started_at=now, ended_at=now)
        db.add_all([shown, hidden, idle, gap])
        await db.flush()
        db.add_all(HostGapTeam(gap_id=gap.id, preset_id=team.id, elapsed=1.0, seen={}) for team in (shown, hidden, idle))
    monkeypatch.setattr(operations, "REPORT_ROWS", 1)

    body = await _report(user_store)

    assert [row["preset_id"] for row in body["gap_teams"]] == [shown.id]
    assert body["left_out"]["waiting_teams"] == 1  # the idle team needs no start


async def test_an_entry_that_ends_before_its_count_leaves_nothing_out(user_store):
    from fastapi import Response

    from app.api.v1.operations import get_host_report

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with user_store.begin() as db:
        own = {"factory_id": await read_factory_instance_id(db)}
        team, gap = AgentTeamPreset(name="team"), HostGap(**own, kind="sleep", started_at=now, ended_at=now)
        db.add_all([
            team, gap, HostGap(**own, kind="controller", started_at=now, ended_at=now),
            HostLevel(**own, source_key="d", reason="free_space", level="warning", started_at=now),
            HostHold(**own, disk_key="d", reason="free_space", started_at=now, last_read_at=now),
            HostHoldException(**own, disk_key="d", reason="free_space", granted_at=now, expires_at=now)])
        await db.flush()
        db.add(HostGapTeam(gap_id=gap.id, preset_id=team.id, elapsed=1.0, seen={}))
    # One ends before each count, in the order of the counts. The team's gap stays for its own count.
    ends = [delete(HostLevel), delete(HostHold), delete(HostHoldException),
            delete(HostGap).where(HostGap.kind == "controller"), delete(HostGapTeam)]
    async with user_store() as db:
        scalar = db.scalar

        async def ended_before_the_count(statement):
            if "count(" in str(statement):
                await db.execute(ends.pop(0))
            return await scalar(statement)

        db.scalar = ended_before_the_count
        report = await get_host_report(Response(), db)
    names = ("levels", "holds", "exceptions", "gaps", "gap_teams")
    assert not ends and [len(report[name]) for name in names] == [1, 1, 1, 2, 1]
    assert [report["left_out"][name] for name in names] == [0] * 5


async def test_compact_host_report_is_admin_only_and_keeps_recent_latest_rows(user_store, monkeypatch):
    from app.services.host_disks import Disk, FolderDisk
    from app.services.host_reader import host_reader
    from app.services.host_reader_process import DiskReading, Space
    from app.services.host_monitoring_storage import REPORT_SERIES

    current = DiskReading(Disk("8:1", "ext4", (FolderDisk("data", Path("/private/data"), "8:1", "ext4", None),), True),
                          Space(20, 100, None, None, False))
    monkeypatch.setattr(host_reader, "readings", lambda: (current,))
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with user_store.begin() as db:
        factory = await read_factory_instance_id(db)
        for identity, key, kind, age, free in (
            (factory, "8:1", "disk", 60, 10), (factory, "8:1", "disk", 0, 20),
            (factory, "memory", "memory", 0, 15), (factory, "memory", "memory", 60, 30),
            (factory, "old-disk", "disk", 3600, 40),
            (factory, "swap", "swap", 0, 50), (uuid4(), "other-factory", "disk", 0, 60),
        ):
            db.add(HostReading(factory_id=identity, source_key=key, kind=kind,
                               observed_at=now - timedelta(seconds=age), values={"free_bytes": free}))
    with gated_app(user_store) as app:
        async with user_store() as db, member(app, db) as person, anonymous(app) as nobody, admin(app, db) as operator:
            path = HOST + "?summary=true"
            assert (await person.get(path)).status_code == 403
            assert (await nobody.get(path)).status_code == 401
            reply = await operator.get(path)
            assert reply.status_code == 200 and reply.headers["Cache-Control"] == "no-store"
            body = reply.json()
            assert {row["source_key"]: row["values"]["free_bytes"] for row in body["readings"]} == {"8:1": 20, "memory": 30, "swap": 50}
            assert body["current_readings"][0]["folders"] == [["data", "/private/data"]]
            assert "current_levels" in body and "current_holds" in body
            assert not any(body.get(name) for name in ("levels", "holds", "gaps", "gap_teams", "exceptions"))
            assert "other-factory" not in reply.text and "old-disk" not in reply.text
            assert body["left_out"]["series"] == 0
            assert body["observed_at"]
            async with user_store.begin() as store:
                store.add_all(HostReading(factory_id=factory, source_key=f"disk:{index}", kind="disk",
                                          observed_at=now, values={"free_bytes": index})
                              for index in range(REPORT_SERIES + 3))
            capped = (await operator.get(path)).json()
            assert len(capped["readings"]) == REPORT_SERIES and capped["left_out"]["series"] == 6
            assert {"8:1", "memory", "swap"} <= {row["source_key"] for row in capped["readings"]}


async def test_host_policy_rolls_back_if_audit_fails(user_store, monkeypatch):
    from app.models.database import HostPolicyOverride
    from app.services import host_settings

    original = host_settings.audit.record_event

    async def fail(*args, **kwargs):
        if kwargs["after_values"]["host_setting"] == "hold_memory":
            raise RuntimeError("synthetic audit failure")
        return await original(*args, **kwargs)

    monkeypatch.setattr(host_settings.audit, "record_event", fail)
    async with user_store() as db:
        with pytest.raises(RuntimeError, match="synthetic audit failure"):
            await host_settings.change(db, {"memory_min_mb": 789, "hold_memory": False})
        await db.rollback()
    async with user_store() as db:
        assert await db.scalar(select(HostPolicyOverride)) is None
        assert await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "host_setting_changed")) is None
    assert host_settings.current().memory_min_mb == 3456


EXCEPTIONS = HOST + "/exceptions"
FREE_SPACE = {"source_key": "8:1", "reason": "free_space"}


@pytest.fixture
def held_host(user_store, monkeypatch, clock):  # noqa: F811
    """Two problems hold new work, in the levels that the routes use."""
    from app.api.v1 import operations
    from app.services.host_levels import HostLevels

    levels = HostLevels(user_store)
    levels.observe((disk(**CRITICAL), disk("8:2", "/tmp", **CRITICAL)))
    monkeypatch.setattr(operations, "host_levels", levels)
    return levels


@pytest.mark.parametrize("who", ["admin", "local admin", "admin's phone", "admin demoted meanwhile", "admin signed out meanwhile",
                                 "Director", "member", "emergency key", "nobody"])
async def test_who_may_start_and_end_an_exception(user_store, held_host, monkeypatch, who):
    """#3705. Only a person who is an admin at that moment, and not with a phone. A refusal changes nothing."""
    from app.api.v1 import operations

    async with user_store.begin() as db:
        db.add(AgentTeamPreset(id=1, name="team"))
    with gated_app(user_store) as app:
        async with user_store() as db:
            kinds = {"local admin": lambda: local_person(app, db, "admin"), "Director": lambda: director(app, db, 1),
                     "member": lambda: member(app, db), "emergency key": lambda: emergency_key(app),
                     "nobody": lambda: anonymous(app)}
            async with admin(app, db) as other, kinds.get(who, lambda: admin(app, db))() as caller:
                newest = (await db.scalars(select(FactoryUser).order_by(FactoryUser.id.desc()))).first()
                if who == "admin's phone":
                    caller.headers[USER_SESSION_HEADER] = await create_session(db, newest.id, "mobile", None)
                    await db.commit()
                running = (await other.post(EXCEPTIONS, json=FREE_SPACE | {"source_key": "8:2"})).json()["id"]
                if who.endswith("meanwhile"):  # after the guard of the route, before the check at the write
                    lock = operations.serialize_policy_write

                    async def late(session):
                        await lock(session)
                        if "demoted" in who:
                            await session.execute(update(FactoryUser).where(FactoryUser.id == newest.id).values(role="member"))
                        else:
                            await session.execute(delete(UserSession).where(UserSession.user_id == newest.id))

                    monkeypatch.setattr(operations, "serialize_policy_write", late)
                started = await caller.post(EXCEPTIONS, json=FREE_SPACE)
                ended = await caller.delete(f"{EXCEPTIONS}/{running}")
    if who in ("admin", "local admin"):
        assert (started.status_code, ended.status_code) == (201, 204)
        assert {key: str(one.id) for key, one in held_host.exceptions().items()} == {
            ("8:1", "free_space"): started.json()["id"]}
        async with user_store() as db:
            events = (await db.execute(select(
                FactoryAuditEvent.event_kind, FactoryAuditEvent.actor_user_id, FactoryAuditEvent.correlation_id,
                FactoryAuditEvent.before_values, FactoryAuditEvent.after_values).order_by(FactoryAuditEvent.id))).all()
        assert [tuple(event) for event in events[1:]] == [
            ("host_hold_exception_started", newest.id, started.json()["id"], None, {"host_condition": "free_space"}),
            ("host_hold_exception_ended", newest.id, running, {"host_condition": "free_space"}, None)]
    else:
        refused = 401 if who == "nobody" else 403
        assert (started.status_code, ended.status_code) == (refused, refused)
        assert set(held_host.exceptions()) == {("8:2", "free_space")}


async def test_the_report_and_the_refusals_of_an_exception(user_store, held_host):
    with gated_app(user_store) as app:
        async with user_store() as db, admin(app, db) as caller:
            granted = (await caller.post(EXCEPTIONS, json=FREE_SPACE)).json()
            holds = (await caller.get(HOST)).json()["current_holds"]
            assert holds == {"restoring": False, "held": [["8:2", "free_space"]], "excepted": [granted]}
            assert datetime.fromisoformat(granted["expires_at"]) == NOW + timedelta(hours=4)
            for body in (FREE_SPACE, FREE_SPACE | {"source_key": "8:9"}):
                reply = await caller.post(EXCEPTIONS, json=body)
                assert reply.status_code == 409 and reply.headers["cache-control"] == "no-store"
            assert (await caller.post(EXCEPTIONS, json={"source_key": "8:2"})).status_code == 422
            address = f"{EXCEPTIONS}/{granted['id']}"
            assert [(await caller.delete(address)).status_code for _ in range(2)] == [204, 404]
            holds = (await caller.get(HOST)).json()["current_holds"]
            assert holds == {"restoring": False, "held": [["8:1", "free_space"], ["8:2", "free_space"]], "excepted": []}


async def test_sign_of_life_admin_secret_storage_audit_and_fixed_test(user_store, monkeypatch, caplog):
    from unittest.mock import AsyncMock
    from app.services import host_settings, host_sign_of_life

    secret = "https://monitor.example/synthetic-secret"
    test = HOST + "/sign-of-life/test"
    call = AsyncMock(return_value=True)
    monkeypatch.setattr(host_sign_of_life, "call", call)
    with gated_app(user_store) as app:
        async with user_store() as db, admin(app, db) as operator, member(app, db) as person, anonymous(app) as nobody:
            assert (await person.post(test)).status_code == 403
            assert (await nobody.post(test)).status_code == 401
            before = (await operator.get(POLICY)).json()
            assert before["sign_of_life_configured"] is False
            denied = await operator.patch(POLICY, json={"sign_of_life_url": "http://monitor.example/synthetic-secret"})
            assert denied.status_code == 422 and "synthetic-secret" not in denied.text
            malformed = await operator.patch(POLICY, json=[secret])
            assert malformed.status_code == 422 and secret not in malformed.text
            saved = await operator.patch(POLICY, json={"sign_of_life_url": secret},
                                         headers={"If-Match": before["policy_revision"]})
            assert saved.status_code == 200 and saved.json()["sign_of_life_configured"] is True
            assert saved.json()["policy_revision"] != before["policy_revision"]
            assert "sign_of_life_url" not in saved.json() and secret not in saved.text
            assert secret not in (await operator.get(POLICY)).text
            sent = await operator.post(test)
            assert sent.json() == {"ok": True} and sent.headers["Cache-Control"] == "no-store"
            call.assert_awaited_once_with(secret)
            call.return_value = False
            assert (await operator.post(test)).json() == {"ok": False}
            monkeypatch.setattr(host_settings, "_overrides", {})
            await host_settings.load(db)
            assert host_settings.sign_of_life_url() == secret
            stale = await operator.patch(POLICY, json={"sign_of_life_url": None},
                                         headers={"If-Match": before["policy_revision"]})
            assert stale.status_code == 409
            cleared = await operator.patch(POLICY, json={"sign_of_life_url": None})
            assert not cleared.json()["sign_of_life_configured"]
    async with user_store() as db:
        facts = list(await db.scalars(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "host_setting_changed")))
    assert len(facts) == 2
    assert secret not in str([(row.before_values, row.after_values) for row in facts])
    assert secret not in caplog.text


async def test_sign_of_life_secret_driver_failure_returns_fixed_error(user_store, monkeypatch, caplog):
    from app.services import host_settings

    secret = "https://monitor.example/synthetic-secret"

    async def refused(*args, **kwargs):
        raise RuntimeError(secret)

    monkeypatch.setattr(host_settings, "change", refused)
    with gated_app(user_store) as app:
        async with user_store() as db, admin(app, db) as operator:
            for patch in ({"sign_of_life_url": secret}, {"free_warning_gib": 25}):
                answer = await operator.patch(POLICY, json=patch)
                assert answer.status_code == 503
                assert answer.json() == {"detail": "Host settings could not be saved."}
    assert secret not in caplog.text
