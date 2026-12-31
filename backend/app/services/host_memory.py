"""Memory, swap and Linux pressure readings, independent of disk probes (#3457)."""
from dataclasses import dataclass, field
from datetime import datetime
from math import isfinite
from pathlib import Path
from typing import NamedTuple

from app.services.host_reader import STALE_SECONDS

MIB = 1024**2
MEMORY_KEY = ("memory", "memory")
SWAP_KEY = ("swap", "swap")
MEMORY_KEYS = {MEMORY_KEY, SWAP_KEY}
CRITICAL_SECONDS = 600


@dataclass(frozen=True)
class MemoryReading:
    total_bytes: int | None = None
    free_bytes: int | None = None
    swap_total_bytes: int | None = None
    swap_free_bytes: int | None = None
    pressure: dict = field(default_factory=dict)


def _meminfo(path: Path) -> dict[str, int]:
    wanted = {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}
    found = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return found
    for line in lines:
        name, _, value = line.partition(":")
        if name not in wanted:
            continue
        try:
            amount, unit = value.split()
            if unit == "kB" and int(amount) >= 0:
                found[name] = int(amount) * 1024
        except ValueError:
            continue
    for total, free in (("MemTotal", "MemAvailable"), ("SwapTotal", "SwapFree")):
        if total in found and free in found and found[free] > found[total]:
            del found[free]
    return found


def _pressure(path: Path) -> dict:
    found = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return found
    for line in lines:
        try:
            kind, *fields = line.split()
            values = dict(item.split("=", 1) for item in fields)
            averages = {key: float(values[key]) for key in ("avg10", "avg60", "avg300")}
            total = int(values["total"])
            if kind in {"some", "full"} and total >= 0 and all(isfinite(x) and 0 <= x <= 100 for x in averages.values()):
                found[kind] = averages | {"total": total}
        except (ValueError, KeyError):
            continue
    return found


def read_memory(proc: Path = Path("/proc")) -> MemoryReading:
    memory = _meminfo(proc / "meminfo")
    pressure = {name: values for name in ("cpu", "memory", "io")
                if (values := _pressure(proc / "pressure" / name))}
    return MemoryReading(memory.get("MemTotal"), memory.get("MemAvailable"),
                         memory.get("SwapTotal"), memory.get("SwapFree"), pressure)


class MemoryHold(NamedTuple):
    started_at: datetime
    read_at: datetime


class MemoryCondition:
    """The immediate hold and its slower, independently confirmed critical level."""
    def __init__(self) -> None:
        self.hold: MemoryHold | None = None
        self.low_since: float | None = None
        self.better_since: float | None = None
        self._clock: float | None = None
        self._limit: int | None = None

    def observe(self, free: int | None, limit: int, now: datetime, clock: float,
                better_seconds: int) -> tuple[bool | None, bool, bool]:
        gap = self._clock is None or not 0 < clock - self._clock <= STALE_SECONDS
        limit_changed = self._limit != limit
        if gap or limit_changed:
            self.low_since = self.better_since = None
        self._limit, self._clock = limit, clock
        if free is None:
            self.low_since = self.better_since = None
            return None, gap, limit_changed
        low = free // MIB < limit
        if low:
            self.hold = MemoryHold(self.hold.started_at if self.hold else now, now)
            self.better_since = None
            if self.low_since is None:
                self.low_since = clock
        else:
            self.low_since = None
            if self.hold:
                if self.better_since is None:
                    self.better_since = clock
                self.hold = (None if clock - self.better_since >= better_seconds
                             else MemoryHold(self.hold.started_at, now))
        return low, gap, limit_changed

    def critical(self, clock: float) -> bool:
        return self.low_since is not None and clock - self.low_since >= CRITICAL_SECONDS
