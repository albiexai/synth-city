"""Report memory and disk availability without gating activation."""
from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

from app.services.installation.engine import CheckContext

from . import RECOMMENDED, MachineCheck, Reading

MEMINFO = Path("/proc/meminfo")


def _memory_mib() -> int | None:
    try:
        with MEMINFO.open(encoding="utf-8") as file:
            for line in file:
                key, _, value = line.partition(":")
                if key == "MemAvailable":
                    amount, unit = value.split()
                    if unit == "kB":
                        return int(amount) // 1024
    except (OSError, ValueError):
        return None
    return None


async def _memory(ctx: CheckContext) -> Reading:
    available = await asyncio.to_thread(_memory_mib)
    if available is None or available < 0:
        return Reading("unknown", "Available memory could not be read")
    limit = ctx.settings.github_min_available_memory_mb
    evidence = {"available_MiB": str(available), "threshold_MiB": str(limit)}
    if available < limit:
        return Reading("warn", "Available memory is below the dispatch threshold", evidence)
    return Reading("pass", "Available memory meets the dispatch threshold", evidence)


async def _disk(ctx: CheckContext) -> Reading:
    try:
        usage = await asyncio.to_thread(shutil.disk_usage, ctx.layout.layout.state_dir)
    except OSError:
        return Reading("unknown", "Free disk space could not be read")
    limit = ctx.layout.layout.disk_warn_gb
    evidence = {"available_GiB": str(usage.free // (1024 ** 3)), "threshold_GiB": str(limit)}
    if usage.free < limit * (1024 ** 3):
        return Reading("warn", "Free disk space is below the configured threshold", evidence)
    return Reading("pass", "Free disk space meets the configured threshold", evidence)


CHECKS = (
    MachineCheck("resources.memory", _memory, required_modes=RECOMMENDED),
    MachineCheck("resources.disk", _disk, frozenset({"state_dir", "disk_warn_gb"}), required_modes=RECOMMENDED),
)
