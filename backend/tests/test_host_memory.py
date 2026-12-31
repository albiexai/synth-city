"""Synthetic memory, swap, pressure and shm evidence (#3457)."""
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select

from app.models.database import HostHold, HostReading
from app.services import host_levels, host_settings
from tests.test_host_levels import clock, disk, recorded_levels  # noqa: F401
from tests.test_host_monitoring_storage import monitoring_db  # noqa: F401

pytestmark = pytest.mark.asyncio
MIB = 1024**2
MEMORY = ("memory", "memory")
SWAP = ("swap", "swap")


def reading(free=2999, total=16000, swap_total=0, swap_free=0, pressure=None):
    from app.services.host_memory import MemoryReading

    def as_bytes(value):
        return None if value is None else value * MIB

    return MemoryReading(as_bytes(total), as_bytes(free), as_bytes(swap_total), as_bytes(swap_free), pressure or {})


async def test_proc_reading_no_swap_no_pressure_and_valid_pressure(tmp_path):
    from app.services.host_memory import read_memory

    (tmp_path / "meminfo").write_text("MemTotal: 16384000 kB\nMemAvailable: 3072000 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")
    first = read_memory(tmp_path)
    assert first.total_bytes == 16000 * MIB and first.free_bytes == 3000 * MIB
    assert first.swap_total_bytes == 0 and not first.pressure
    directory = tmp_path / "pressure"
    directory.mkdir()
    (directory / "memory").write_text("some avg10=1.25 avg60=2.00 avg300=0.25 total=1234\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=5\n")
    (directory / "cpu").write_text("some avg10=bad total=1\n")
    second = read_memory(tmp_path)
    assert second.pressure == {"memory": {"some": {"avg10": 1.25, "avg60": 2.0, "avg300": 0.25, "total": 1234},
                                            "full": {"avg10": 0.0, "avg60": 0.0, "avg300": 0.0, "total": 5}}}
    (tmp_path / "meminfo").write_text("MemAvailable: -1 kB\nSwapTotal: 10 kB\nSwapFree: 20 kB\n")
    invalid = read_memory(tmp_path)
    assert invalid.free_bytes is None and invalid.swap_free_bytes is None


async def test_memory_hold_immediate_notice_only_after_ten_minutes(clock, monitoring_db, monkeypatch):
    _, sessions, _ = monitoring_db
    calls = []
    watch = recorded_levels(sessions, calls)
    await watch.restore()
    monkeypatch.setattr(host_settings, "_overrides", {"memory_min_mb": 3000})
    watch.observe_memory(reading())
    assert watch.holds().held == {MEMORY} and watch.levels() == {}
    await watch.store()
    async with sessions() as db:
        holds = list(await db.scalars(select(HostHold)))
        assert [(h.disk_key, h.reason) for h in holds] == [MEMORY]
        assert {r.kind for r in await db.scalars(select(HostReading))} == {"memory"}
    for _ in range(9):
        clock.seconds += 60
        watch.observe_memory(reading())
        assert watch.holds().held == {MEMORY} and not watch.levels()
    await watch.store()
    assert all(not call for call in calls)
    clock.seconds += 60
    watch.observe_memory(reading())
    assert watch.levels()[MEMORY].level == "critical"
    await watch.store()
    first_id = watch.levels()[MEMORY].start_id
    clock.seconds += 60
    watch.observe_memory(reading())
    await watch.store()
    assert {start_id for call in calls for start_id, _ in call} == {first_id}
    assert calls[-1] == [(first_id, "critical")]
    clock.seconds += 60
    watch.observe_memory(reading(free=None))
    assert watch.holds().held == {MEMORY} and watch.levels()[MEMORY].start_id == first_id
    for _ in range(5):
        clock.seconds += 60
        watch.observe_memory(reading(free=3000))
        assert watch.holds().held == {MEMORY} and watch.levels()[MEMORY].start_id == first_id
    clock.seconds += 60
    watch.observe_memory(reading(free=3000))
    await watch.store()
    assert not watch.holds().held and not watch.levels() and calls[-1] == []


async def test_short_memory_pressure_unknown_and_five_better_minutes(clock, monkeypatch):
    watch = host_levels.HostLevels(None)
    monkeypatch.setattr(host_settings, "_overrides", {"memory_min_mb": 3000})
    for _ in range(6):
        watch.observe_memory(reading())
        clock.seconds += 60
    watch.observe_memory(reading(free=None))
    assert watch.holds().held == {MEMORY} and not watch.levels()
    for _ in range(5):
        clock.seconds += 60
        watch.observe_memory(reading(free=3000))
        assert watch.holds().held == {MEMORY} and not watch.levels()
    clock.seconds += 60
    watch.observe_memory(reading(free=3000))
    assert not watch.holds().held and not watch.levels()
    watch.observe_memory(reading())
    assert watch.holds().held == {MEMORY}
    monkeypatch.setattr(host_settings, "_overrides", {"memory_min_mb": 3000, "hold_memory": False})
    assert not watch.holds().held


async def test_changed_memory_limit_requires_fresh_critical_proof(clock, monkeypatch):
    watch = host_levels.HostLevels(None)
    monkeypatch.setattr(host_settings, "_overrides", {"memory_min_mb": 3000})
    for _ in range(6):
        watch.observe_memory(reading())
        clock.seconds += 60
    monkeypatch.setattr(host_settings, "_overrides", {"memory_min_mb": 4000})
    for _ in range(10):
        watch.observe_memory(reading())
        assert watch.holds().held == {MEMORY} and not watch.levels()
        clock.seconds += 60
    watch.observe_memory(reading())
    assert watch.levels()[MEMORY].level == "critical"


async def test_memory_gap_and_restore_keep_hold_without_old_pending_dwell(clock, monitoring_db, monkeypatch):
    _, sessions, _ = monitoring_db
    monkeypatch.setattr(host_settings, "_overrides", {"memory_min_mb": 3000})
    first = recorded_levels(sessions, [])
    await first.restore()
    for _ in range(6):
        first.observe_memory(reading())
        clock.seconds += 60
    await first.store()
    restored = recorded_levels(sessions, [])
    await restored.restore()
    assert restored.holds().held == {MEMORY} and not restored.levels()
    for _ in range(10):
        restored.observe_memory(reading())
        assert not restored.levels()
        clock.seconds += 60
    clock.seconds += 151  # break the pending proof even when the next reading is low
    for _ in range(10):
        restored.observe_memory(reading())
        assert not restored.levels()
        clock.seconds += 60
    restored.observe_memory(reading())
    assert restored.levels()[MEMORY].level == "critical"
    established = restored.levels()[MEMORY].start_id
    await restored.store()
    clock.seconds += 601
    after_gap = recorded_levels(sessions, [])
    await after_gap.restore()
    assert not after_gap.holds().held
    after_gap.observe_memory(reading())
    assert after_gap.holds().held == {MEMORY} and after_gap.levels()[MEMORY].start_id == established


async def test_memory_and_swap_recovery_require_continuous_better_readings(clock, monkeypatch):
    watch = host_levels.HostLevels(None)
    monkeypatch.setattr(host_settings, "_overrides", {"memory_min_mb": 3000, "swap_warning_percent": 80})
    for _ in range(11):
        watch.observe_memory(reading(swap_total=100, swap_free=19))
        clock.seconds += 60
    original = {key: level.start_id for key, level in watch.levels().items()}
    assert set(original) == {MEMORY, SWAP}
    watch.observe_memory(reading(free=3000, swap_total=100, swap_free=20))
    clock.seconds += 301
    for _ in range(5):
        watch.observe_memory(reading(free=3000, swap_total=100, swap_free=20))
        assert watch.holds().held == {MEMORY}
        assert {key: level.start_id for key, level in watch.levels().items()} == original
        clock.seconds += 60
    watch.observe_memory(reading(free=3000, swap_total=100, swap_free=20))
    assert not watch.holds().held and not watch.levels()


async def test_established_memory_level_survives_restart_with_hold_disabled(clock, monitoring_db, monkeypatch):
    _, sessions, _ = monitoring_db
    monkeypatch.setattr(host_settings, "_overrides", {"memory_min_mb": 3000, "hold_memory": False})
    first = recorded_levels(sessions, [])
    await first.restore()
    for _ in range(11):
        first.observe_memory(reading())
        clock.seconds += 60
    established = first.levels()[MEMORY].start_id
    assert not first.holds().held
    await first.store()
    resumed = recorded_levels(sessions, [])
    await resumed.restore()
    resumed.observe_memory(reading())
    assert resumed.levels()[MEMORY].start_id == established and not resumed.holds().held
    await resumed.store()
    clock.seconds += 60
    recovering = recorded_levels(sessions, [])
    await recovering.restore()
    for _ in range(5):
        recovering.observe_memory(reading(free=3000))
        assert recovering.levels()[MEMORY].start_id == established and not recovering.holds().held
        clock.seconds += 60
    recovering.observe_memory(reading(free=3000))
    assert not recovering.levels() and not recovering.holds().held
    clock.seconds += 60
    recovering.observe_memory(reading())
    assert not recovering.levels() and not recovering.holds().held


async def test_swap_warning_strict_no_swap_and_pressure_shm_records(clock, monitoring_db, monkeypatch):
    _, sessions, _ = monitoring_db
    monkeypatch.setattr(host_settings, "_overrides", {"swap_warning_percent": 80})
    watch = recorded_levels(sessions, [])
    await watch.restore()
    watch.observe_memory(reading(free=6000, swap_total=100, swap_free=20))
    assert not watch.levels()
    clock.seconds += 60
    watch.observe_memory(reading(free=6000, swap_total=100, swap_free=19, pressure={"cpu": {"some": {"avg10": 0.5}}}))
    assert watch.levels()[SWAP].level == "warning" and not watch.holds().held
    watch.observe((disk(folder="/dev/shm", total=100 * MIB, free=90 * MIB),))
    await watch.store()
    async with sessions() as db:
        rows = list(await db.scalars(select(HostReading)))
        assert any(row.kind == "shm" and row.values["total_bytes"] == 100 * MIB for row in rows)
        assert any(row.kind == "pressure" and row.values == {"some": {"avg10": 0.5}} for row in rows)
        swap_count = sum(row.kind == "swap" for row in rows)
    for _ in range(6):
        clock.seconds += 60
        watch.observe_memory(reading(free=6000))
    assert SWAP not in watch.levels() and not watch.holds().held
    await watch.store()
    async with sessions() as db:
        assert sum(row.kind == "swap" for row in await db.scalars(select(HostReading))) == swap_count


async def test_dispatch_memory_gate_preserves_reason_and_immediate_raw_fallback(clock, monkeypatch):
    from app.services import github_dispatch_service as dispatch_module

    watch = host_levels.HostLevels(None)
    monkeypatch.setattr(host_settings, "_overrides", {"memory_min_mb": 3000})
    monkeypatch.setattr(dispatch_module, "host_levels", watch)
    service = dispatch_module.github_dispatch_service
    observed = []
    monkeypatch.setattr(dispatch_module.end_times, "observe_host_hold", observed.append)
    monkeypatch.setattr(service, "_available_memory_mb", lambda: None)
    assert service._host_wait_reason() is None
    watch.observe_memory(reading())
    assert service._host_wait_reason() == "queued_low_memory"
    watch.observe((disk(free=1 * MIB),))
    assert service._host_wait_reason() == "queued_low_disk"
    monkeypatch.setattr(dispatch_module, "host_levels", host_levels.HostLevels(None))
    monkeypatch.setattr(service, "_available_memory_mb", lambda: 2999)
    assert service._host_wait_reason() == "queued_low_memory"
    assert service._host_wait_reason(observe=False) == "queued_low_memory"
    assert observed == [False, True, True, True]


async def test_running_samples_memory_independently_of_disk_rounds(clock, monitoring_db):
    _, sessions, _ = monitoring_db

    class Reader:
        @asynccontextmanager
        async def running(self, **_):
            self.on_readings((disk(),))
            yield

    watch = host_levels.HostLevels(sessions, memory_reader=lambda: reading())
    reader = Reader()
    async with watch.running(reader):
        assert MEMORY in watch.holds().held and MEMORY not in watch.levels()
        reader.on_readings(())
        assert MEMORY in watch.holds().held
    async with sessions() as db:
        assert any(row.kind == "memory" for row in await db.scalars(select(HostReading)))


async def test_an_exception_for_memory_ends_with_its_hold(clock, monitoring_db, monkeypatch):
    """#3705. The hold of the memory starts before its level, so the exception follows the hold."""
    from tests.test_host_levels import grant

    _, sessions, _ = monitoring_db
    watch = recorded_levels(sessions, [])
    monkeypatch.setattr(host_settings, "_overrides", {"memory_min_mb": 3000})
    watch.observe_memory(reading())
    await grant(watch, sessions, MEMORY)
    for free in [2999] * 12 + [None] + [3000] * 5:
        clock.seconds += 60
        watch.observe_memory(reading(free=free))
        assert set(watch.exceptions()) == {MEMORY} and not watch.holds().held
    clock.seconds += 60
    watch.observe_memory(reading(free=3000))
    assert not watch.exceptions() and not watch.holds().held
    watch.observe_memory(reading())
    assert watch.holds().held == {MEMORY}
