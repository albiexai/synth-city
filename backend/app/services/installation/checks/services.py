"""Check service state, the configured SQLite database, and backup age."""
from __future__ import annotations

import asyncio
import sqlite3
import stat
from contextlib import closing
from datetime import UTC, timedelta
from pathlib import Path
from urllib.parse import unquote, urlencode, urlsplit

from sqlalchemy import select
from sqlalchemy.engine import URL, make_url
from sqlalchemy.util import asbool

from app.models.database import Backup
from app.services.installation.engine import CheckContext, Fix

from . import DEDICATED, RECOMMENDED, MachineCheck, Reading, read_command

SQLITE_PROBE_TIMEOUT_SECONDS = 1


async def _units(ctx: CheckContext) -> Reading:
    layout = ctx.layout.layout
    units = (("controller", layout.controller_unit), ("tmux", layout.tmux_unit))
    if any(not unit or unit.startswith("-") for _, unit in units):
        return Reading("unknown", "A Dedicated service name is unavailable")
    rows = await asyncio.gather(*(
        read_command("systemctl", "show", "--property=LoadState,ActiveState", "--", unit)
        for _, unit in units
    ))
    evidence = {}
    for (name, _), output in zip(units, rows):
        if output is None:
            evidence[name] = "unknown"
            continue
        fields = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
        load, active = fields.get("LoadState"), fields.get("ActiveState")
        if load in {"masked", "not-found", "error", "bad-setting"}:
            evidence[name] = "unavailable"
        elif load == "loaded" and active in {"active", "inactive", "failed", "activating", "deactivating", "reloading"}:
            evidence[name] = active
        else:
            evidence[name] = "unknown"
    if {"unavailable", "inactive", "failed"}.intersection(evidence.values()):
        return Reading("fail", "A configured service is inactive or unavailable", evidence)
    if set(evidence.values()) != {"active"}:
        return Reading("unknown", "A configured service state could not be confirmed", evidence)
    return Reading("pass", "The configured services are active", evidence)


def _database_path(url: URL, use_uri: bool) -> Path | None:
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        return None
    if use_uri:
        parsed = urlsplit(url.database)
        if (parsed.scheme != "file" or parsed.netloc not in {"", "localhost"}
                or not parsed.path or unquote(parsed.path) == ":memory:"):
            return None
        return Path(unquote(parsed.path))
    return Path(url.database)


def _sqlite_flag(values: tuple[str, ...]) -> bool | None:
    """Return unknown for an unrecognized or contradictory boolean option."""
    boolean_values = set()
    for value in values:
        if value.lower() in {"yes", "on", "true"}:
            boolean_values.add(True)
        elif value.lower() in {"no", "off", "false"}:
            boolean_values.add(False)
        elif value.isascii() and value.isdecimal():
            boolean_values.add(any(digit != "0" for digit in value))
        else:
            return None
    if len(boolean_values) > 1:
        return None
    return True in boolean_values


def _check_database(database_url: str) -> Reading:
    url = make_url(database_url)
    use_uri = url.get_backend_name() == "sqlite" and asbool(url.query.get("uri", False))
    options = dict(url.normalized_query) if use_uri else {}
    modes = options.pop("mode", ())
    immutable = _sqlite_flag(options.get("immutable", ()))
    locking_disabled = _sqlite_flag(options.get("nolock", ()))
    if "ro" in modes or immutable is True:
        return Reading("fail", "The configured SQLite database is read-only")
    if immutable is None or locking_disabled is not False or options.get("vfs") or len(set(modes)) > 1:
        return Reading("unknown", "SQLite connection restrictions prevent a safe write-lock probe")
    path = _database_path(url, use_uri)
    if path is None or any(mode not in {"rw", "rwc"} for mode in modes):
        return Reading("unknown", "The write-lock probe needs a configured SQLite file")
    options.pop("uri", None)
    query = "mode=rw"
    if options:
        query += "&" + urlencode(options, doseq=True)
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return Reading("unknown", "The configured SQLite database is not a regular file")
        # mode=rw refuses to create a database if the configured file disappears.
        with closing(sqlite3.connect(path.absolute().as_uri() + "?" + query, uri=True,
                                     timeout=SQLITE_PROBE_TIMEOUT_SECONDS)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.rollback()
    except sqlite3.Error as error:
        code = getattr(error, "sqlite_errorcode", 0) & 0xFF
        if code in {sqlite3.SQLITE_READONLY, sqlite3.SQLITE_PERM, sqlite3.SQLITE_AUTH}:
            return Reading("fail", "The configured database refused a write transaction")
        return Reading("unknown", "The configured database write lock could not be confirmed")
    except OSError:
        return Reading("unknown", "The configured SQLite database could not be accessed")
    return Reading("pass", "A write transaction began and rolled back on the configured database")


async def _database(ctx: CheckContext) -> Reading:
    return await asyncio.to_thread(_check_database, ctx.settings.database_url)


async def _backup(ctx: CheckContext) -> Reading:
    if ctx.session_factory is None:
        return Reading("unknown", "Backup history could not be read")
    async with asyncio.timeout(5):
        async with ctx.session_factory() as session:
            row = (await session.execute(
                select(Backup.id, Backup.created_at).order_by(Backup.created_at.desc(), Backup.id.desc()).limit(1)
            )).first()
    if row is None:
        return Reading(
            "warn", "No backup is recorded",
            fix=Fix(kind="info", text="Create a backup from the operator interface."),
        )
    created = row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=UTC)
    if created > ctx.now:
        return Reading("unknown", "The latest backup timestamp is in the future")
    evidence = {"backup_id": str(row.id), "created_at": created.isoformat()}
    if ctx.now - created > timedelta(hours=ctx.layout.layout.backup_max_age_hours):
        return Reading(
            "warn", "The latest backup is older than the configured threshold", evidence,
            Fix(kind="info", text="Create a fresh backup from the operator interface."),
        )
    return Reading("pass", "The latest backup is within the configured threshold", evidence)


CHECKS = (
    MachineCheck("services.units_active", _units, frozenset({"controller_unit", "tmux_unit"}), modes=DEDICATED),
    MachineCheck("services.database_writable", _database),
    # #2073 (H3): an acknowledged backup warning lapses when a new backup is taken.
    MachineCheck("services.backup_age", _backup, frozenset({"backup_max_age_hours"}), required_modes=RECOMMENDED,
                 ack_fingerprint=lambda result: f"backup:{result.evidence.get('backup_id', '')}"),
)
