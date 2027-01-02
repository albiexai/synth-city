"""Sign in the first admin from the factory's own computer, or end all of that person's access.

Importing ``app.database`` can move the files of an older installation. So every check runs before that import,
reads only, and leaves no file behind.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import pwd
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import URL

from app.cli.doctor import _Parser, _read_only_engine

_START_FIRST = "Start the controller of this version first, then run this command again."


class _Refused(Exception):
    """The message is shown as it is, so it never holds a setting's value or a code."""


def _port(value: str) -> int:
    port = int(value)
    if not 1 <= port <= 65535:
        raise ValueError
    return port


def _settings():
    try:
        from app.config import settings
    except Exception as exc:
        # The text of a settings error can hold a secret value.
        raise _Refused(f"The factory's settings cannot be read ({type(exc).__name__}). Check backend/.env, "
                       "and run this command as the user that runs the controller.") from None
    return settings


def _sqlite_file(configured: Path, *, explicit: bool) -> Path:
    """The file that the controller opens. An upgraded factory can still name the old one; its binding is only read."""
    from app import upgrade_bootstrap as upgrade

    if not explicit:
        return configured
    record = upgrade._bindings(Path.home().resolve() / upgrade.NEW_HOME / upgrade.BINDING_NAME)
    entry = record["resources"].get("database")
    if entry and entry["state"] == "active" and configured == Path(entry["old_path"]):
        return Path(entry["new_path"])
    return configured


def _check_owner(file: Path) -> None:
    owner = file.stat().st_uid
    if owner == os.geteuid():
        return
    try:
        name = pwd.getpwuid(owner).pw_name
    except KeyError:
        name = f"#{owner}"
    raise _Refused(f"The factory's database belongs to the user {name}. "
                   f"Run this command as that user: sudo -u '{name}' bash scripts/synth-city sign-in")


def _read_only_url(settings) -> str | URL:
    from app.upgrade_bootstrap import _database_choice

    url, configured = _database_choice(settings.database_url, None)
    if url.get_backend_name() != "sqlite":
        return settings.database_url
    if configured is None:
        raise _Refused("This factory has no database file.")
    file = _sqlite_file(configured, explicit="database_url" in settings.model_fields_set)
    if not file.is_file():
        raise _Refused(f"The factory's database does not exist yet. {_START_FIRST}")
    _check_owner(file)
    wal, shm = (Path(f"{file}{suffix}").exists() for suffix in ("-wal", "-shm"))
    if wal and not shm:
        raise _Refused(f"The factory's database was not closed cleanly. {_START_FIRST}")
    # Even a read-only open of an idle WAL database creates both files and leaves them.
    return URL.create("sqlite+aiosqlite", database=str(file), query={} if wal else {"immutable": "1"})


def _check_no_move_is_pending(settings) -> None:
    from app.upgrade_bootstrap import moves_are_pending

    if moves_are_pending(
        settings.database_url, settings.bridge_attachment_dir, test_instance=settings.test_instance,
        database_explicit="database_url" in settings.model_fields_set,
        attachment_explicit="bridge_attachment_dir" in settings.model_fields_set,
    ):
        raise _Refused(f"The controller still has to move files of an older installation. {_START_FIRST} If it says "
                       "this again, see \"From the factory's own computer\" in docs/guide/users-and-team-directors.md.")


async def _first_admin(url: str | URL) -> int:
    """Read the id with plain statements: ``bootstrap_user_id`` would create a missing admin."""
    engine = _read_only_engine(url)
    try:
        async with engine.connect() as connection:
            if engine.dialect.name != "sqlite":
                await connection.execute(text("SET TRANSACTION READ ONLY"))
            await connection.execute(text("SELECT sign_in_method, remembered, supervisor_control FROM user_sessions LIMIT 1"))
            await connection.execute(text("SELECT handle_sha256, flow FROM signin_attempts LIMIT 1"))
            user_id = await connection.scalar(text(
                "SELECT id FROM factory_users "
                "WHERE is_bootstrap AND removed_at IS NULL AND browser_actor_admission >= 0"))
    except Exception as exc:
        raise _Refused(f"The factory's database cannot be read, or an older version made it ({type(exc).__name__}). "
                       f"{_START_FIRST}") from None
    finally:
        await engine.dispose()
    if user_id is None:
        raise _Refused(f"This factory has no first admin yet. {_START_FIRST}")
    return user_id


async def _end_all(db, user_id: int) -> int:
    from app.services.factory_audit_service import derive_actor, record_event
    from app.services.team_directors_service import end_all_access

    ended = await end_all_access(db, user_id, reason="signed_out_everywhere")
    await record_event(
        db, event_kind="user_signed_out_everywhere", source="sign_in_command",
        occurred_at=datetime.now(UTC).replace(tzinfo=None), actor=derive_actor(actor_kind="system"),
        action_outcome="applied", sanitized_reason=f"ended_sessions={ended}",
    )
    await db.commit()
    return ended


async def _guarded_database(settings) -> tuple[str | URL, int]:
    """Check the installation without importing the writable database."""
    try:
        url = _read_only_url(settings)
        _check_no_move_is_pending(settings)
    except (OSError, RuntimeError) as exc:
        raise _Refused(f"The files of this installation cannot be checked ({type(exc).__name__}). {_START_FIRST} "
                       "Use the user that runs the controller.") from None
    return url, await _first_admin(url)


async def _instance_id(connection) -> UUID:
    value = await connection.scalar(text("SELECT instance_id FROM factory_instance WHERE id = 1"))
    return UUID(str(value))


async def issue_code(settings, *, expected_instance_id: UUID | None = None) -> str:
    """Issue a code after the same checks as sign-in, without printing it."""
    await _guarded_database(settings)

    # From here on the application may be imported: it has no file to move.
    from app import database
    from app.services.local_signin import issue_local_code

    try:
        if expected_instance_id is None:
            async with database.AsyncSessionLocal() as db:
                return await issue_local_code(db)
        # Verify the writable connection itself. The session joins this transaction;
        # the outer commit publishes the code only after the checked write succeeds.
        async with database.engine.begin() as connection:
            if await _instance_id(connection) != expected_instance_id:
                raise _Refused("The local factory's database has changed.")
            async with database.AsyncSessionLocal(bind=connection) as db:
                return await issue_local_code(db)
    finally:
        await database.engine.dispose()


async def _run(args: argparse.Namespace) -> None:
    settings = _settings()
    if args.end_all:
        _, user_id = await _guarded_database(settings)
        from app import database

        try:
            async with database.AsyncSessionLocal() as db:
                ended = await _end_all(db, user_id)
                print(f"Ended sessions of the first admin: {ended}. Unused sign-in codes no longer work.")
                print("The running controller closes live terminals within 10 seconds.")
                return
        finally:
            await database.engine.dispose()
    code = await issue_code(settings)
    print("Open this link on this computer within 10 minutes:")
    print(f"http://localhost:{args.port or settings.port}/sign-in#code={code}")
    print("Or type this code in the terminal client:")
    print(code)
    print("The code works once. A newer one cancels it.")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="synth-city sign-in", description="Sign in as the first admin from the factory's computer.")
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--port", type=_port, metavar="N", help="The port in the link. Default: the controller's port.")
    choice.add_argument("--end-all", action="store_true",
                        help="End every session, browser Mail credential and live terminal of the first admin.")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code)
    if not args.end_all and not sys.stdout.isatty():
        print("The sign-in code is shown only in a terminal. Run this command without a pipe or a redirect.",
              file=sys.stderr)
        return 3
    try:
        asyncio.run(_run(args))
    except _Refused as exc:
        print(exc, file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"The command did not finish ({type(exc).__name__}). Try again. If it fails again, check "
              "that the controller runs, and that you are the user that runs it.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
