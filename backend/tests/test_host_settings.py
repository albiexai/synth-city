"""Admin host policy and report, including actual authorization and persistence."""
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.config import Settings, settings
from app.models.database import FactoryAuditEvent, HostReading, HostLevel, HostHold, HostGap
from app.services.instance_identity import read_factory_instance_id
from tests.auth_clients import admin, anonymous, gated_app, member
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


async def test_compact_host_report_is_admin_only_and_keeps_recent_latest_rows(user_store, monkeypatch):
    from app.services.host_disks import Disk, FolderDisk
    from app.services.host_reader import host_reader
    from app.services.host_reader_process import DiskReading, Space

    current = DiskReading(Disk("8:1", "ext4", (FolderDisk("data", Path("/private/data"), "8:1", "ext4", None),), True),
                          Space(20, 100, None, None, False))
    monkeypatch.setattr(host_reader, "readings", lambda: (current,))
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with user_store.begin() as db:
        factory = await read_factory_instance_id(db)
        for identity, key, kind, age, free in (
            (factory, "8:1", "disk", 60, 10), (factory, "8:1", "disk", 0, 20),
            (factory, "memory", "memory", 0, 30), (factory, "old-disk", "disk", 3600, 40),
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
