"""Growth from the existing disk readings, with synthetic fixtures only (#3446)."""
from datetime import timedelta, timezone
from uuid import uuid4

import pytest

from app.models.database import HostReading
from app.services import host_levels, host_settings
from tests.test_host_levels import GIB, clock, disk, recorded_levels, unknown, watch  # noqa: F401
from tests.test_host_monitoring_storage import NOW, monitoring_db  # noqa: F401

pytestmark = pytest.mark.asyncio
GROWTH = ("8:1", "growth")


def growth(watch, device="8:1"):
    level = watch.levels().get((device, "growth"))
    return level.level if level else None


def hour(watch, free=200 * GIB):
    for _ in range(61):
        watch.read(disk(free=free))


def burst(watch, minutes):
    for _ in range(minutes):
        watch.read(disk(free=30 * GIB))


async def test_december_growth_warns_on_first_day(watch):
    # #3412 reports decimal GB endpoints only; interpolate a synthetic minute series.
    gb, minutes = 10**9, 28 * 60
    total = (375 + 581) * gb
    warned = None
    for minute in range(minutes + 1):
        used = 164 * gb + 211 * gb * minute // minutes
        watch.read(disk(total=total, free=total - used))
        if growth(watch) and warned is None:
            warned = minute
        assert not watch.holds().held
    assert warned is not None and 60 <= warned < 24 * 60
    for _ in range(24 * 60 + 6):
        watch.read(disk(total=total, free=581 * gb))
    assert growth(watch) is None
    assert len(watch._growth._samples["8:1"]) <= 24 * 60 + 1


async def test_short_fill_and_empty_never_sets_growth_hold(watch):
    hour(watch)
    for _ in range(9):  # high rate, but space remains above the separate free-space limit
        burst(watch, 1)
        assert growth(watch) == "warning" and not watch.holds().held
    watch.read(disk(free=200 * GIB))
    for _ in range(5):
        watch.read(disk(free=200 * GIB))
        assert not watch.holds().held
    assert growth(watch) is None


async def test_critical_growth_requires_ten_continuous_minutes_and_five_better_minutes(watch):
    hour(watch)
    burst(watch, 10)
    assert growth(watch) == "warning" and not watch.holds().held
    burst(watch, 1)
    assert growth(watch) == "critical" and watch.holds().held == {GROWTH}
    first = watch.levels()[GROWTH].start_id
    for _ in range(5):
        watch.read(disk(free=200 * GIB))
        assert watch.holds().held == {GROWTH} and watch.levels()[GROWTH].start_id == first
    watch.read(disk(free=200 * GIB))
    assert growth(watch) is None and not watch.holds().held


async def test_new_installation_waits_for_hour_and_gap_breaks_proof(watch):
    for _ in range(60):
        watch.read(disk(free=900 * GIB, total=1600 * GIB))
    assert growth(watch) is None
    watch.read(disk(free=850 * GIB, total=1600 * GIB))  # exactly 50 GiB, still more than 12 hours
    assert growth(watch) is None
    watch.read(disk(free=850 * GIB - 1, total=1600 * GIB))
    assert growth(watch) == "warning"
    watch.read(disk(free=700 * GIB, total=1600 * GIB), seconds=151)
    assert growth(watch) == "warning" and not watch.holds().held  # unknown does not clear
    for _ in range(59):
        watch.read(disk(free=700 * GIB, total=1600 * GIB))
    assert growth(watch) == "warning"
    for _ in range(6):
        watch.read(disk(free=700 * GIB, total=1600 * GIB))
    assert growth(watch) is None


async def test_growth_rate_strictly_below_twelve_hours_and_independent_disks(watch):
    for _ in range(60):
        watch.read(disk(free=130 * GIB), disk("8:2", "/tmp", free=130 * GIB))
    watch.read(disk(free=120 * GIB), disk("8:2", "/tmp", free=120 * GIB - 1))
    assert growth(watch) is None and growth(watch, "8:2") == "warning"
    watch.read(disk(free=100 * GIB, total=2000 * GIB))  # resized: not a valid growth delta
    assert growth(watch) is None and not watch.holds().held
    assert set(watch._growth._samples) == {"8:1"}  # missing devices do not keep histories


async def test_growth_needs_full_hour_at_slowest_accepted_cadence(watch):
    for _ in range(23):
        watch.read(disk(free=900 * GIB, total=1600 * GIB), seconds=150)
    watch.read(disk(free=849 * GIB, total=1600 * GIB), seconds=150)
    assert growth(watch) is None
    watch.read(disk(free=849 * GIB, total=1600 * GIB), seconds=150)
    assert growth(watch) == "warning"


async def test_growth_critical_limit_is_strict(watch):
    hour(watch, free=40 * GIB)
    for _ in range(11):
        watch.read(disk(free=20 * GIB))  # exactly one hour of remaining space
        assert growth(watch) == "warning" and not watch.holds().held
    for _ in range(10):
        watch.read(disk(free=20 * GIB - 1))
        assert not watch.holds().held
    watch.read(disk(free=20 * GIB - 1))
    assert watch.holds().held == {GROWTH}


async def test_unknown_growth_keeps_existing_hold_and_resets_pending_timer(watch):
    hour(watch)
    burst(watch, 6)
    watch.read(unknown())
    burst(watch, 10)
    assert growth(watch) == "warning" and not watch.holds().held
    hour(watch)
    burst(watch, 11)
    assert watch.holds().held == {GROWTH}
    for _ in range(10):
        watch.read(unknown())
    assert watch.holds().held == {GROWTH}
    watch.read(disk(free=200 * GIB))  # no trend is known yet
    assert watch.holds().held == {GROWTH}


async def test_growth_restore_is_factory_local_and_replays_early_rounds(clock, monitoring_db):
    _, sessions, factory_id = monitoring_db
    old = uuid4()
    async with sessions.begin() as db:
        for minute in range(61):
            at = NOW - timedelta(minutes=60 - minute)
            for identity, space in ((factory_id, disk(free=200 * GIB)),
                                    (old, disk(free=500 * GIB, total=2000 * GIB))):
                db.add(HostReading(factory_id=identity, **host_levels.HostLevels._reading(space, at)))
    restored = recorded_levels(sessions, [])
    restored._restoring = True
    clock.seconds = 60
    restored.observe((disk(free=30 * GIB),))
    assert growth(restored) is None
    await restored.restore(NOW.replace(tzinfo=timezone.utc))
    assert growth(restored) == "warning" and not restored.holds().held
    for _ in range(5):
        clock.seconds += 60
        restored.observe((disk(free=30 * GIB),))
    await restored.store()
    clock.seconds += 60
    resumed = recorded_levels(sessions, [])
    await resumed.restore()
    resumed.observe((disk(free=30 * GIB),))
    for _ in range(9):  # restart must not count the earlier pending critical minutes
        clock.seconds += 60
        resumed.observe((disk(free=30 * GIB),))
        assert not resumed.holds().held
    clock.seconds += 60
    resumed.observe((disk(free=30 * GIB),))
    assert resumed.holds().held == {GROWTH}
    await resumed.store()
    clock.seconds += 60
    restarted = recorded_levels(sessions, [])
    await restarted.restore()
    restarted.observe((unknown(),))
    assert restarted.holds().held == {GROWTH}
    clock.seconds += 601
    after_gap = recorded_levels(sessions, [])
    await after_gap.restore()
    after_gap.observe((disk(free=30 * GIB),))
    assert not after_gap.holds().held


async def test_growth_history_rejects_live_and_stored_clock_reversal(watch, clock, monkeypatch, monitoring_db):
    hour(watch)
    monkeypatch.setattr(host_levels, "_now", lambda: NOW + timedelta(seconds=clock.seconds - 600))
    watch.read(disk(free=30 * GIB))
    assert growth(watch) is None and not watch.holds().held

    _, sessions, factory_id = monitoring_db
    async with sessions.begin() as db:
        for minute in range(61):
            db.add(HostReading(factory_id=factory_id, **host_levels.HostLevels._reading(
                disk(free=200 * GIB), NOW - timedelta(minutes=60 - minute))))
        db.add(HostReading(factory_id=factory_id, **host_levels.HostLevels._reading(
            disk(free=200 * GIB), NOW + timedelta(hours=1))))
    clock.seconds = 60
    monkeypatch.setattr(host_levels, "_now", lambda: NOW + timedelta(seconds=clock.seconds))
    restored = recorded_levels(sessions, [])
    await restored.restore(NOW)
    restored.observe((disk(free=30 * GIB),))
    assert growth(restored) is None and not restored.holds().held


@pytest.mark.parametrize(("overrides", "before", "after"), [
    ({"growth_gib_per_day": 5}, 900, 890),
    ({"growth_warning_hours": 13}, 130, 120),
])
async def test_growth_uses_configured_warning_limits(watch, monkeypatch, overrides, before, after):
    monkeypatch.setattr(host_settings, "_overrides", overrides)
    hour(watch, free=before * GIB)
    watch.read(disk(free=after * GIB))
    assert growth(watch) == "warning" and not watch.holds().held


async def test_growth_uses_configured_critical_limit_and_hold_switch(watch, monkeypatch):
    overrides = {"growth_critical_hours": 2, "hold_growth": False}
    monkeypatch.setattr(host_settings, "_overrides", overrides)
    hour(watch, free=100 * GIB)
    for _ in range(6):
        watch.read(disk(free=60 * GIB))  # 1.5 hours of free space
    overrides["growth_critical_hours"] = 2.5  # changed limit needs its own continuous proof
    for _ in range(10):
        watch.read(disk(free=60 * GIB))
        assert growth(watch) == "warning"
    watch.read(disk(free=60 * GIB))
    assert growth(watch) == "critical" and not watch.holds().held
    overrides["hold_growth"] = True
    watch.read(disk(free=60 * GIB))
    assert watch.holds().held == {GROWTH}


@pytest.mark.parametrize(("kept", "omitted"), [("8:1", "8:2"), ("8:2", "8:1")])
async def test_growth_repeated_timestamp_breaks_live_and_restored_proof(clock, monkeypatch, monitoring_db, kept, omitted):
    _, sessions, factory_id = monitoring_db
    kept_key, omitted_key = (kept, "growth"), (omitted, "growth")

    def both(free):
        return disk(kept, free=free * GIB), disk(omitted, "/tmp", free=free * GIB)

    async with sessions.begin() as db:
        for minute in range(60):
            at = NOW - timedelta(minutes=60 - minute)
            for row in both(200):
                db.add(HostReading(factory_id=factory_id, **host_levels.HostLevels._reading(row, at)))
    live = recorded_levels(sessions, [])
    await live.restore(NOW - timedelta(minutes=1))
    live.observe(both(200))
    assert all(len(live._growth._samples[device]) == 61 for device in (kept, omitted))
    await live.store()
    clock.seconds += 60
    monkeypatch.setattr(host_levels, "_now", lambda: NOW + timedelta(seconds=clock.seconds - 60))
    live.observe((disk(kept, free=200 * GIB),))  # equal wall time but the other disk is absent
    await live.store()
    resumed = recorded_levels(sessions, [])
    await resumed.restore(NOW)
    for _ in range(59):
        clock.seconds += 60
        for watcher in (live, resumed):
            watcher.observe(both(30))
            assert all(growth(watcher, device) is None for device in (kept, omitted))
            assert not watcher.holds().held
    clock.seconds += 60
    for watcher in (live, resumed):
        watcher.observe(both(10))
        assert growth(watcher, kept) == "warning" and growth(watcher, omitted) is None
        assert not watcher.holds().held
    for minute in range(1, 11):
        clock.seconds += 60
        for watcher in (live, resumed):
            watcher.observe(both(10))
            assert growth(watcher, omitted) == "warning"
            assert watcher.holds().held == ({kept_key} if minute == 10 else set())
    clock.seconds += 60
    for watcher in (live, resumed):
        watcher.observe(both(10))
        assert watcher.holds().held == {kept_key, omitted_key}


async def test_growth_first_hour_uses_elapsed_time_after_wall_advance(watch, clock, monkeypatch):
    for _ in range(59):
        watch.read(disk(free=200 * GIB))
    monkeypatch.setattr(host_levels, "_now", lambda: NOW + timedelta(seconds=clock.seconds + 60))
    watch.read(disk(free=30 * GIB))  # only 3540 elapsed seconds since the first sample
    assert growth(watch) is None and not watch.holds().held
    watch.read(disk(free=30 * GIB))
    assert growth(watch) == "warning" and not watch.holds().held


@pytest.mark.parametrize("wall_adjustment", [0, -30])
async def test_growth_projection_uses_elapsed_time_at_strict_critical_limit(watch, clock, monkeypatch, wall_adjustment):
    watch.observe((disk(free=121 * GIB),))
    for minute in range(1, 73):
        if minute == 50:
            monkeypatch.setattr(host_levels, "_now", lambda: NOW + timedelta(seconds=clock.seconds + wall_adjustment))
        watch.read(disk(free=(121 - minute) * GIB))
        assert watch.holds().held == ({GROWTH} if minute == 72 else set())


async def test_growth_wall_gap_breaks_proof_even_at_valid_elapsed_cadence(watch, clock, monkeypatch):
    hour(watch)
    monkeypatch.setattr(host_levels, "_now", lambda: NOW + timedelta(seconds=clock.seconds + 91))
    watch.read(disk(free=30 * GIB))  # 151 wall seconds, only 60 elapsed seconds
    assert growth(watch) is None and not watch.holds().held
    assert len(watch._growth._samples["8:1"]) == 1
