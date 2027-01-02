"""Host monitoring storage and startup rules on isolated databases."""
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import database
from app.config import settings
from app.models.database import (
    Base, FactoryAuditEvent, FactoryInstance, HostGap, HostGapTeam, HostHold, HostHoldException,
    HostLevel, HostPolicyOverride, HostReading, Project,
)
from app.services.host_monitoring_storage import prepare_host_monitoring_start
from app.services.instance_identity import install_factory_instance, read_factory_instance_id


pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 31, 12)
HOST_TABLES = [HostReading, HostLevel, HostHold, HostHoldException, HostGap, HostGapTeam, HostPolicyOverride]


def sqlite_url(path):
    return f"sqlite+aiosqlite:///{path}"


@pytest_asyncio.fixture
async def legacy_db(request, tmp_path, monkeypatch):
    schema = None
    url = sqlite_url(tmp_path / "legacy.db")
    if request.param == "postgresql":
        url = os.environ.get("SYNTH_CITY_TEST_POSTGRES_URL", "")
        if not url:
            pytest.skip("Set SYNTH_CITY_TEST_POSTGRES_URL to a disposable database")
        pytest.importorskip("asyncpg")
        schema = f"host_monitoring_{uuid4().hex}"
    engine = create_async_engine(
        url, connect_args={"server_settings": {"search_path": schema}} if schema else {},
    )
    session = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(settings, "database_url", url)
    monkeypatch.setattr(settings, "test_instance", True)
    tables_before_upgrade = [
        table for table in Base.metadata.tables.values() if not table.name.startswith("host_monitoring_")
    ]
    try:
        async with engine.begin() as conn:
            if schema:
                await conn.execute(text(f"CREATE SCHEMA {schema}"))
            await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables_before_upgrade))
            await install_factory_instance(conn)
        async with session.begin() as db:
            instance_id = await read_factory_instance_id(db)
            db.add(Project(name="Legacy project", path="/legacy/project"))
        yield engine, session, instance_id
    finally:
        if schema:
            async with engine.begin() as conn:
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await engine.dispose()


@pytest.mark.parametrize("legacy_db", ["sqlite", "postgresql"], indirect=True)
async def test_existing_database_gains_monitoring_tables_at_startup(legacy_db):
    engine, session, instance_id = legacy_db
    expected_tables = {model.__tablename__ for model in HOST_TABLES}
    async with engine.connect() as conn:
        before = set(await conn.run_sync(lambda sync: inspect(sync).get_table_names()))
    assert before.isdisjoint(expected_tables)

    for _start in range(2):
        await database.init_db()
        async with engine.connect() as conn:
            after = set(await conn.run_sync(lambda sync: inspect(sync).get_table_names()))
        assert before | expected_tables <= after
        async with session() as db:
            assert await read_factory_instance_id(db) == instance_id
            assert await db.scalar(select(Project.name)) == "Legacy project"


@pytest.mark.parametrize("legacy_db", ["sqlite", "postgresql"], indirect=True)
async def test_an_older_table_of_levels_gets_ids_that_stay(legacy_db):
    engine, session, instance_id = legacy_db
    async with engine.begin() as conn:
        await conn.run_sync(HostLevel.__table__.create)
        await conn.execute(text("ALTER TABLE host_monitoring_levels DROP COLUMN start_id"))
        for source in ("one", "two"):
            await conn.execute(text(
                "INSERT INTO host_monitoring_levels (factory_id, source_key, reason, level, started_at) "
                f"VALUES ('{instance_id.hex}', '{source}', 'free_space', 'warning', '2026-12-31 12:00:00')"))

    async def start_ids():
        await database.init_db()
        async with session() as db:
            rows = list(await db.scalars(select(HostLevel).order_by(HostLevel.source_key)))
        assert [(row.source_key, row.level, row.started_at) for row in rows] == [
            ("one", "warning", NOW), ("two", "warning", NOW)]
        return [row.start_id for row in rows]

    first = await start_ids()
    assert None not in first and len(set(first)) == 2
    assert await start_ids() == first
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE host_monitoring_levels SET start_id = NULL WHERE source_key = 'two'"))
    one, two = await start_ids()
    assert one == first[0] and two not in (None, *first)


@pytest_asyncio.fixture
async def monitoring_db(tmp_path):
    path = tmp_path / "monitoring.db"
    engine = create_async_engine(sqlite_url(path))
    session = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await install_factory_instance(conn)
        async with session() as db:
            instance_id = await read_factory_instance_id(db)
        yield path, session, instance_id
    finally:
        await engine.dispose()


def _hold(factory_id, last_read_at, disk_key="main", reason="free_space"):
    return HostHold(
        factory_id=factory_id, disk_key=disk_key, reason=reason,
        started_at=last_read_at, last_read_at=last_read_at,
    )


def _exception(hold, granted_at):
    return HostHoldException(
        factory_id=hold.factory_id, disk_key=hold.disk_key, reason=hold.reason,
        granted_at=granted_at, expires_at=granted_at + timedelta(hours=4),
    )


def _reading(factory_id, observed_at):
    return HostReading(factory_id=factory_id, source_key="main", kind="disk",
                       observed_at=observed_at, values={"free_bytes": 100})


@pytest.mark.parametrize(("minutes", "keeps_hold", "left"), [
    (5, True, timedelta(hours=3)), (10, True, timedelta(seconds=1)), (11, False, timedelta(hours=3)),
    (5, True, timedelta(0)), (11, False, timedelta(hours=-1))])
async def test_start_keeps_only_recent_holds_and_audits_exception_end(monitoring_db, minutes, keeps_hold, left):
    """#3753: also an exception that expired while the factory was off gets its end, once and without the disk."""
    _, session, factory_id = monitoring_db
    hold = _hold(factory_id, NOW - timedelta(minutes=minutes), "synthetic-disk")
    exception = _exception(hold, NOW + left - timedelta(hours=4))
    async with session.begin() as db:
        db.add_all([hold, exception])

    for _start in range(2):
        async with session.begin() as db:
            holds = await prepare_host_monitoring_start(db, now=NOW.replace(tzinfo=timezone.utc))
            assert [(row.disk_key, row.reason) for row in holds] == (
                [("synthetic-disk", "free_space")] if keeps_hold else [])

    async with session() as db:
        assert await db.scalar(select(HostHoldException)) is None
        event = (await db.scalars(select(FactoryAuditEvent))).one()
        assert (event.actor_kind, event.occurred_at, event.correlation_id) == ("system", NOW, str(exception.id))
        assert (event.event_kind, event.sanitized_reason, event.fact_time, event.before_values) == (
            ("host_hold_exception_ended_on_start", None, None, None) if left > timedelta(0) else
            ("host_hold_exception_ended", "expired", NOW + left, {"host_condition": "free_space"}))
        assert "synthetic-disk" not in str([getattr(event, column.key) for column in FactoryAuditEvent.__table__.columns])


async def test_restored_backup_drops_stale_hold_and_exception_but_keeps_readings(monitoring_db, tmp_path):
    path, session, factory_id = monitoring_db
    hold = _hold(factory_id, NOW - timedelta(days=1))
    cutoff = NOW - timedelta(hours=48)
    async with session.begin() as db:
        db.add_all([hold, _exception(hold, NOW - timedelta(hours=2)),
                    _reading(factory_id, cutoff - timedelta(seconds=1)),
                    _reading(factory_id, cutoff), _reading(factory_id, hold.last_read_at)])

    restored_path = tmp_path / "restored.db"
    with closing(sqlite3.connect(path)) as original, closing(sqlite3.connect(restored_path)) as restored:
        original.backup(restored)
    engine = create_async_engine(sqlite_url(restored_path))
    restored_session = async_sessionmaker(engine)
    try:
        async with restored_session.begin() as db:
            assert await read_factory_instance_id(db) == factory_id
            assert await prepare_host_monitoring_start(db, now=NOW) == []
        async with restored_session() as db:
            assert await db.scalar(select(HostHold)) is None
            assert await db.scalar(select(HostHoldException)) is None
            remaining = await db.scalars(select(HostReading.observed_at).order_by(HostReading.observed_at))
            assert list(remaining) == [cutoff, hold.last_read_at]
    finally:
        await engine.dispose()


async def test_start_isolates_factory_rows_and_returns_each_disk_and_reason(monitoring_db):
    _, session, first = monitoring_db
    second = uuid4()
    main = _hold(first, NOW)
    async with session.begin() as db:
        db.add_all([main, _hold(first, NOW, "other"), _hold(first, NOW, reason="growth"),
                    _hold(second, NOW - timedelta(days=1)), _exception(main, NOW),
                    _exception(_hold(second, NOW), NOW), _reading(second, NOW - timedelta(days=3))])

    async with session.begin() as db:
        holds = await prepare_host_monitoring_start(db, now=NOW)
        assert {(row.factory_id, row.disk_key, row.reason) for row in holds} == {
            (first, "main", "free_space"), (first, "main", "growth"), (first, "other", "free_space"),
        }
        assert (await db.scalars(select(HostHold).where(HostHold.factory_id == second))).one()
        assert (await db.scalars(select(HostHoldException))).one().factory_id == second
        assert (await db.scalars(select(HostReading))).one().factory_id == second
        # A second controller on the host reads its own installation identity.
        instance = await db.get(FactoryInstance, 1)
        instance.instance_id = second
        await db.flush()
        assert await prepare_host_monitoring_start(db, now=NOW) == []
        assert set(await db.scalars(select(HostHold.factory_id))) == {first}


@pytest.mark.parametrize("legacy_db", ["sqlite", "postgresql"], indirect=True)
async def test_initialize_restores_committed_host_policy(legacy_db, monkeypatch):
    from app.services import host_settings

    _, session, factory_id = legacy_db
    monkeypatch.setattr(host_settings, "_overrides", {})
    await database.init_db()  # additive upgrade of a database without host policy storage
    async with session.begin() as db:
        db.add(HostPolicyOverride(factory_id=factory_id, values={"memory_min_mb": 4321}))
    await database.init_db()
    assert host_settings.current().memory_min_mb == 4321


@pytest.mark.parametrize("legacy_db", ["sqlite", "postgresql"], indirect=True)
@pytest.mark.parametrize("stored", [{"free_critical_gib": 15}, {"unknown_policy_marker": 1}, ["damaged_policy_marker"]])
async def test_initialize_recovers_invalid_stored_policy(legacy_db, monkeypatch, caplog, stored):
    from app.config import HostPolicy
    from app.services import host_settings
    from tests.auth_clients import admin, gated_app

    _, session, factory_id = legacy_db
    monkeypatch.setattr(host_settings, "_overrides", {})
    monkeypatch.setattr(host_settings, "_stored_policy_in_use", True, raising=False)
    monkeypatch.setattr(settings, "github_min_available_memory_mb", 3456)
    monkeypatch.setattr(settings, "host_monitoring", HostPolicy())
    await database.init_db()
    async with session.begin() as db:
        db.add(HostPolicyOverride(factory_id=factory_id, values=stored))
    monkeypatch.setattr(settings, "host_monitoring", HostPolicy(free_warning_gib=12))
    await database.init_db()
    assert host_settings.current().memory_min_mb == 3456
    assert host_settings.current().free_warning_gib == 12
    assert host_settings.current().free_critical_gib == 5
    warnings = [record.getMessage() for record in caplog.records if record.name == host_settings.__name__]
    assert warnings == ["Stored host settings are invalid; using configured defaults until repaired"]
    original = host_settings.audit.record_event

    async def fail_after_repair(*args, **kwargs):
        if kwargs["after_values"]["host_setting"] == "memory_min_mb":
            raise RuntimeError("synthetic audit failure")
        return await original(*args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(host_settings.audit, "record_event", fail_after_repair)
        async with session() as db:
            with pytest.raises(RuntimeError, match="synthetic audit failure"):
                await host_settings.change(db, {"memory_min_mb": 4321})
            await db.rollback()
    url = "/api/v1/health/host/settings"
    with gated_app(session) as app:
        async with session() as db, admin(app, db) as caller:
            fallback = (await caller.get(url)).json()
            assert fallback["stored_policy_in_use"] is False and fallback["repair_guidance"]
            for patch in ({}, {"memory_min_mb": -1}):
                assert (await caller.patch(url, json=patch)).status_code == 422
            async with session() as check:
                assert (await check.get(HostPolicyOverride, factory_id)).values == stored
                assert not list(await check.scalars(select(FactoryAuditEvent).where(
                    FactoryAuditEvent.event_kind == "host_setting_changed")))
            repaired = await caller.patch(url, json={"memory_min_mb": 4321})
            assert repaired.status_code == 200
            assert repaired.json()["stored_policy_in_use"] is True
            assert repaired.json()["repair_guidance"] is None
            assert repaired.json()["memory_min_mb"] == 4321
    async with session() as db:
        assert (await db.get(HostPolicyOverride, factory_id)).values == {"memory_min_mb": 4321}
        facts = list(await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "host_setting_changed")))
    assert {fact.after_values["host_setting"] for fact in facts} == {"stored_policy_in_use", "memory_min_mb"}
    assert "policy_marker" not in str([fact.after_values for fact in facts])
    await database.init_db()
    assert host_settings.current().memory_min_mb == 4321


@pytest.mark.parametrize("legacy_db", ["sqlite"], indirect=True)
async def test_initialize_propagates_policy_database_failure(legacy_db, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    await database.init_db()
    original = AsyncSession.get

    async def unavailable(db, entity, *args, **kwargs):
        if entity is HostPolicyOverride:
            raise OSError("synthetic database read failure")
        return await original(db, entity, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "get", unavailable)
    with pytest.raises(OSError, match="synthetic database read failure"):
        await database.init_db()
