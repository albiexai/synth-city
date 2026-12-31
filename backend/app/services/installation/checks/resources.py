"""Report memory and disk availability without gating activation."""
from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

from app.services import host_settings
from app.services.installation.acknowledgements import default_fingerprint
from app.services.installation.engine import CheckContext, CheckResult

from . import RECOMMENDED, MachineCheck, Reading

MEMINFO = Path("/proc/meminfo")
_THRESHOLD_KEYS = {"resources.memory": "threshold_MiB", "resources.disk": "threshold_GiB"}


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
    if ctx.host_policy_unknown:  # #3686: a stored limit can be higher than the configured one
        return Reading("unknown", "The memory limit is not known: the stored host settings could not be read or used",
                       {"available_MiB": str(available)})
    policy = host_settings.current(ctx.settings)
    limit = policy.memory_min_mb
    evidence = {"available_MiB": str(available), "threshold_MiB": str(limit),
                "hold_new_work": str(policy.hold_memory).lower()}
    threshold = "dispatch threshold" if policy.hold_memory else "configured threshold (hold disabled)"
    if available < limit:
        return Reading("warn", f"Available memory is below the {threshold}", evidence)
    return Reading("pass", f"Available memory meets the {threshold}", evidence)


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


def resource_fingerprint(code: str, state: str, evidence: dict) -> str | None:
    threshold_key = _THRESHOLD_KEYS.get(code)
    threshold = evidence.get(threshold_key) if threshold_key is not None else None
    return f"{state}:{threshold}" if isinstance(threshold, str) else None


def _threshold_fingerprint(result: CheckResult) -> str:
    return resource_fingerprint(result.id, result.state, result.evidence) or default_fingerprint(result)


CHECKS = (
    MachineCheck("resources.memory", _memory, required_modes=RECOMMENDED,
                 ack_fingerprint=_threshold_fingerprint),
    MachineCheck("resources.disk", _disk, frozenset({"state_dir", "disk_warn_gb"}), required_modes=RECOMMENDED,
                 ack_fingerprint=_threshold_fingerprint),
)
