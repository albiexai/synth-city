"""Continuous per-disk growth from host readings (#3446)."""
from collections import deque
from datetime import datetime, timedelta
from itertools import groupby
from typing import NamedTuple

from app.services.host_reader import STALE_SECONDS
from app.services.host_reader_process import DiskReading

GIB = 1024**3
HOUR = timedelta(hours=1)
DAY = timedelta(hours=24)
MIN_SAMPLES = 25  # a full hour even at the maximum allowed 150-second spacing
MAX_SAMPLES = 24 * 60 + 1  # the reader normally answers once a minute
CRITICAL_SECONDS = 600


class GrowthLimits(NamedTuple):
    daily_gib: float = 50
    warning_hours: float = 12
    critical_hours: float = 1


class Sample(NamedTuple):
    at: datetime
    free: int
    total: int


class GrowthHistory:
    def __init__(self) -> None:
        self._samples: dict[str, deque[Sample]] = {}
        self._critical_since: dict[str, float] = {}
        self._limits: GrowthLimits | None = None

    def clear(self) -> None:
        self._samples.clear()
        self._critical_since.clear()

    def _record(self, samples: dict[str, Sample]) -> None:
        known = {device: sample for device, sample in samples.items()
                 if type(sample.free) is int and type(sample.total) is int and 0 <= sample.free <= sample.total
                 and sample.total > 0}
        # A missing or unreadable device is unknown. Its next sample begins a new history.
        for device in self._samples.keys() - known.keys():
            del self._samples[device]
            self._critical_since.pop(device, None)
        for device, sample in known.items():
            history = self._samples.setdefault(device, deque(maxlen=MAX_SAMPLES))
            if history:
                previous = history[-1]
                elapsed = (sample.at - previous.at).total_seconds()
                if sample.total != previous.total or not 0 < elapsed <= STALE_SECONDS:
                    history.clear()
                    self._critical_since.pop(device, None)
            history.append(sample)
            while history[0].at < sample.at - DAY:
                history.popleft()

    def restore(self, rows, through: datetime) -> None:
        """Replay the ordered, factory-local disk readings; do not restore an unconfirmed critical timer."""
        for at, round_rows in groupby(rows, key=lambda row: row[0]):
            if at > through:  # a clock that was ahead cannot establish a continuous trend at this start
                self.clear()
                continue
            self._record({device: Sample(at, values.get("free_bytes"), values.get("total_bytes"))
                          for _, device, values in round_rows if isinstance(values, dict)})

    def observe(self, readings: tuple[DiskReading, ...], now: datetime, clock: float,
                held: set[str], limits: GrowthLimits = GrowthLimits()) -> dict[str, str | None]:
        """Known levels by disk; a missing entry means insufficient continuous evidence."""
        if self._limits != limits:
            self._critical_since.clear()  # a newly configured limit needs its own continuous proof
            self._limits = limits
        self._record({row.disk.device: Sample(now, row.space.free_bytes, row.space.total_bytes)
                      for row in readings if row.disk.device and row.space is not None})
        levels = {}
        for device, history in self._samples.items():
            if len(history) < MIN_SAMPLES:
                continue
            # Use a full hour's actual elapsed time, not the number of samples as a clock.
            hour_ago = next((sample for sample in reversed(history) if sample.at <= now - HOUR), None)
            if hour_ago is None:
                continue
            current = history[-1]
            growth = hour_ago.free - current.free
            seconds = (now - hour_ago.at).total_seconds()
            critical = growth > 0 and current.free * seconds < growth * limits.critical_hours * 3600
            warning = (history[0].free - current.free > limits.daily_gib * GIB
                       or (growth > 0 and current.free * seconds < growth * limits.warning_hours * 3600))
            if critical:
                since = self._critical_since.setdefault(device, clock)
                levels[device] = "critical" if device in held or clock - since >= CRITICAL_SECONDS else "warning"
            else:
                self._critical_since.pop(device, None)
                levels[device] = "warning" if warning else None
        return levels
