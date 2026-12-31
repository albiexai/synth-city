"""Factory-local host configuration. Published in memory only after a committed change."""
import asyncio
import hashlib
import json
import logging
import sys
from contextlib import suppress
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import HostPolicy, Settings, settings
from app.models.database import HostPolicyOverride
from app.services import factory_audit_service as audit
from app.services.host_sign_of_life import parse_url
from app.services.instance_identity import read_factory_instance_id

_overrides: dict = {}
_stored_policy_in_use = True
logger = logging.getLogger(__name__)
_lock = asyncio.Lock()
_probe: asyncio.subprocess.Process | None = None


class InvalidPolicy(ValueError):
    pass


class PolicyChanged(ValueError):
    pass


def _policy_values(overrides: dict) -> dict:
    return {key: value for key, value in overrides.items() if key != "sign_of_life_url"}


def sign_of_life_url() -> str | None:
    return _overrides.get("sign_of_life_url")


def _validated_policy(values: dict) -> HostPolicy:
    if values.get("sign_of_life_url") is not None:
        parse_url(values["sign_of_life_url"])
    return HostPolicy.model_validate(settings.host_monitoring.model_dump() | _policy_values(values))


def _effective(config: Settings, overrides: dict) -> HostPolicy:
    policy = config.host_monitoring.model_copy(update=_policy_values(overrides))
    if policy.memory_min_mb is None:
        policy = policy.model_copy(update={"memory_min_mb": config.github_min_available_memory_mb})
    return policy


def current(config: Settings | None = None) -> HostPolicy:
    return _effective(config or settings, _overrides)


def _revision(policy: HostPolicy, overrides: dict | None) -> str:
    # The revision fences changes to the durable policy and configured defaults, not cached host readings.
    snapshot = json.dumps([policy.model_dump(), overrides, _effective(settings, {}).model_dump()], sort_keys=True)
    return '"' + hashlib.sha256(snapshot.encode()).hexdigest() + '"'


def describe() -> dict:
    policy = current()
    return policy.model_dump() | {
        "sign_of_life_configured": sign_of_life_url() is not None,
        "default_limits": _effective(settings, {}).model_dump(exclude={"added_folders"}),
        "policy_revision": _revision(policy, _overrides if _stored_policy_in_use else None),
        "stored_policy_in_use": _stored_policy_in_use,
        "repair_guidance": None if _stored_policy_in_use else
        "Stored host settings are invalid. Save a valid nonempty change to replace them.",
    }


def _valid_overrides(values: object) -> dict | None:
    if not isinstance(values, dict):
        return None
    try:
        _validated_policy(values)
    except ValueError:
        return None
    return values.copy()


async def load(db: AsyncSession) -> bool:
    """Publish the stored policy. False: it cannot be used, and the configured defaults apply."""
    global _overrides, _stored_policy_in_use
    row = await db.get(HostPolicyOverride, await read_factory_instance_id(db))
    values = _valid_overrides(row.values if row else {})
    _stored_policy_in_use = values is not None
    _overrides = values or {}
    if not _stored_policy_in_use:
        logger.warning("Stored host settings are invalid; using configured defaults until repaired")
    return _stored_policy_in_use


async def _check_folders(paths: list[str]) -> None:
    # A bad disk must not occupy the API's threads or accumulate stuck probes.
    global _probe
    if not paths:
        return
    if _probe is not None and _probe.returncode is None:
        raise InvalidPolicy("cannot be read")
    script = ("import os, sys; from pathlib import Path; "
              "sys.exit(not all(all(not part.is_symlink() for part in (*reversed(p.parents), p)) and p.is_dir() "
              "and os.access(p, os.R_OK | os.X_OK) for p in map(Path, sys.argv[1:])))")
    try:
        _probe = await asyncio.create_subprocess_exec(sys.executable, "-I", "-c", script, *paths,
                                                       stdout=asyncio.subprocess.DEVNULL,
                                                       stderr=asyncio.subprocess.DEVNULL)
        async with asyncio.timeout(5):
            if await _probe.wait():
                raise InvalidPolicy("cannot be read")
    except (OSError, TimeoutError) as error:
        raise InvalidPolicy("cannot be read") from error
    finally:
        if _probe is not None and _probe.returncode is None:
            with suppress(ProcessLookupError):
                _probe.kill()


async def change(db: AsyncSession, patch: dict, *, expected_revision: str | None = None) -> HostPolicy:
    global _overrides, _stored_policy_in_use
    async with _lock:
        factory_id = await read_factory_instance_id(db)
        row = await db.get(HostPolicyOverride, factory_id)
        before = _valid_overrides(row.values if row else {})
        if expected_revision is not None and expected_revision != _revision(_effective(settings, before or {}), before):
            raise PolicyChanged("Host settings changed. Reload current settings before saving.")
        repairing = before is None
        if not patch:
            if repairing:
                raise InvalidPolicy("a valid nonempty change is required to repair stored host settings")
            return current()
        before = before or {}
        values = before | patch
        try:
            policy = _validated_policy(values)
            if "memory_min_mb" in patch and patch["memory_min_mb"] is None:
                raise ValueError("memory limit is required")
        except ValueError:
            message = "cannot be read" if "added_folders" in patch else "invalid host settings"
            raise InvalidPolicy(message) from None
        if "added_folders" in patch:
            await _check_folders(policy.added_folders)
        old = settings.host_monitoring.model_copy(update=_policy_values(before))
        changes = [("stored_policy_in_use", False, True)] if repairing else []
        for name in patch:
            if name in before and before[name] == values[name]:
                continue
            if name == "sign_of_life_url":
                changes.append((name, before.get(name) is not None, values.get(name) is not None))
                continue
            previous, updated = getattr(old, name), getattr(policy, name)
            if name == "memory_min_mb" and previous is None:
                previous = settings.github_min_available_memory_mb
            if name == "added_folders":  # folder names belong only on the admin endpoint
                previous, updated = len(previous), len(updated)
            changes.append((name, previous, updated))
        for name, previous, updated in changes:
            await audit.record_event(db, event_kind="host_setting_changed", source=__name__,
                                     occurred_at=datetime.now(timezone.utc), actor=audit.derive_actor(actor_kind="operator"),
                                     action_outcome="accepted",
                                     before_values={"host_setting": name, "host_setting_value": previous},
                                     after_values={"host_setting": name, "host_setting_value": updated})
        if row is None:
            db.add(HostPolicyOverride(factory_id=factory_id, values=values))
        else:
            row.values = values
        await db.commit()
        _overrides = values.copy()
        _stored_policy_in_use = True
        return current()
