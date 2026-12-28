"""Close chat before the factory goes back to 4.6, which does not know the chat tables or images (v4.7, #2763, #3396).

Run it with 4.7 still installed, after the Supervisors and the controller were stopped, in the backend folder and as
the user of the controller: ``python -m app.services.conversation.close_for_downgrade``. A second run changes nothing.

No controller may use the database from the first check until the last folder is moved and the last image is deleted.
Two locks keep it out: the one that every start takes, and on SQLite also that of the database file. Importing
``app.database`` can move the files of an older installation, so what needs it is imported only after ``_database`` has
taken care of that.
"""
from __future__ import annotations

import asyncio
import os
import pwd
import shlex
import subprocess
import sys
from collections.abc import Collection, Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, column, event, func, inspect, select, table, text, update
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from app.cli import dependencies, sign_in

if TYPE_CHECKING:
    from app.services.installation.layout import InstallationLayout

REASON = "closed_for_downgrade"
FOLDER = "supervisor-projects-4.7"
_AGAIN = "Nothing was changed. Run this command again when that is solved."


class _Refused(Exception):
    """The message is shown as it is, so it never holds a setting's value, a name or an id."""


def _user_name(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return f"#{uid}"


def _homes(settings) -> tuple[InstallationLayout, list[Path]]:
    """The layout, and the homes where Supervisors keep their conversations. It refuses another user."""
    from app.services.installation.layout import load_layout
    from app.utils.path_utils import scope_users

    found = load_layout()
    if found.errors:
        raise _Refused("The installation layout cannot be read, so the user of the controller is not known.")
    if found.layout.controller_user != _user_name(os.geteuid()):
        raise _Refused("Run this command as the user of the controller.")
    try:
        homes = [user.home for user in scope_users()]
        if found.layout.agent_user != found.layout.controller_user:
            homes.append(Path(pwd.getpwnam(found.layout.agent_user).pw_dir))
    except LookupError:
        raise _Refused("The user of the agents does not exist on this computer.") from None
    return found.layout, list(dict.fromkeys(homes))


@contextmanager
def _no_start(settings) -> Iterator[None]:
    """Hold the lock that every start of a controller takes before it opens the database. A start does not wait."""
    from app.upgrade_bootstrap import reference_phase_lock

    sqlite = make_url(settings.database_url).get_backend_name() == "sqlite"
    if settings.test_instance:
        # Its start takes no lock. The lock of an SQLite file is enough, and PostgreSQL has none like it.
        if not sqlite:
            raise _Refused("A test instance on PostgreSQL can start at any time, so nothing can keep it out.")
        yield
        return
    # The lock is a file in the controller's home folder.
    if not sqlite and Path.home().resolve() != Path(pwd.getpwuid(os.geteuid()).pw_dir).resolve():
        raise _Refused("HOME is not the home folder of this user, so a start of the controller cannot be kept out.")
    with ExitStack() as held:
        try:
            held.enter_context(reference_phase_lock(settings.database_url))
        except (OSError, RuntimeError) as error:
            raise _Refused(f"The start of the controller cannot be locked ({type(error).__name__}). It is starting "
                           "now, or an upgrade is not finished.") from None
        yield


def _engine(database: str | URL) -> AsyncEngine:
    """One connection. On SQLite it has the file for itself, also after a commit, until it is closed."""
    from app.models.base import configure_sqlite_connection

    if not isinstance(database, URL):
        return create_async_engine(database, hide_parameters=True)
    engine = create_async_engine(
        database.set(database=Path(database.database).as_uri(), query={"mode": "rw", "uri": "true"}),
        hide_parameters=True, connect_args={"timeout": 1})

    @event.listens_for(engine.sync_engine, "connect")
    def lock_the_file(connection, _):
        cursor = connection.cursor()
        # First of all: in WAL mode a later change of the locking mode would still let others read.
        cursor.execute("PRAGMA locking_mode=EXCLUSIVE")
        cursor.execute("BEGIN EXCLUSIVE")
        cursor.execute("COMMIT")
        cursor.close()
        configure_sqlite_connection(connection)

    return engine


async def _other_sessions(db: AsyncSession) -> int:
    """How many others use this PostgreSQL database. On SQLite the lock of the file has answered that."""
    if db.get_bind().dialect.name == "sqlite":
        return 0
    await db.execute(text("SELECT pg_stat_clear_snapshot()"))  # else a transaction sees its first answer again
    return await db.scalar(text(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() "
        "AND backend_type IS DISTINCT FROM 'autovacuum worker'"))


async def _check_nobody_uses_it(db: AsyncSession) -> None:
    try:
        others = await _other_sessions(db)
    except Exception as error:
        raise _Refused(f"Nobody can tell whether a controller uses the database ({type(error).__name__}).") from None
    if others != 0:
        raise _Refused("Something else uses the database. Stop the controller first.")


async def _check_supervisors(db: AsyncSession) -> None:
    from app.models.database import SupervisorSession
    from app.services.supervisor_sessions.service import session_name
    from app.services.supervisor_sessions.tmux import PaneProbe

    names = {session_name(row) for row in await db.execute(select(SupervisorSession.id, SupervisorSession.actor_id))}
    if not names:
        return
    try:
        panes = PaneProbe().panes()
    except OSError:
        raise _Refused("Nobody can tell whether a Supervisor still runs: tmux did not answer.") from None
    if names & panes.keys():
        raise _Refused("A Supervisor still runs. Stop the Supervisors first.")


async def _end_everything(db: AsyncSession, now: datetime) -> dict[str, int]:
    """End what 4.6 would leave as it is, in the caller's transaction. It returns how many of each it ended."""
    from app.models.database import (
        ConversationConfirmation, ConversationLink, ConversationLinkCode, ConversationMessage, ConversationPart,
        SessionCache, SupervisorWriterReservation)
    from app.services.conversation.outbound import lock_transaction
    from app.services.conversation.states import MOVES, end_delivery
    from app.services.factory_audit_service import derive_actor, record_event
    from app.services.supervisor_sessions.private_folders import forget_cached_summaries

    link, code, message, request, part, held = (
        ConversationLink, ConversationLinkCode, ConversationMessage, ConversationConfirmation, ConversationPart,
        SupervisorWriterReservation)

    async def end(kind, *which, **values) -> int:
        return (await db.execute(
            update(kind).where(*which).values(**values).execution_options(synchronize_session=False))).rowcount

    def may_become(kind, state: str):
        return kind.state.in_([old for old, targets in MOVES[kind].items() if state in targets])

    connection = await lock_transaction(db)
    failed = {"state": "failed", "state_reason": REASON, "state_changed_at": now}
    cached = select(func.count()).select_from(SessionCache)
    before = await db.scalar(cached)
    ended = {
        "links": await end(link, link.removed_at.is_(None), removed_at=now, removed_reason=REASON),
        "codes": await end(code, code.used_at.is_(None), code.cancelled_at.is_(None), cancelled_at=now),
        # Before the deliveries, whose end would give a reserved request another reason.
        "confirmations": await end(request, may_become(request, "cancelled"), state="cancelled", cancelled_at=now,
                                   cancel_reason=REASON),
        "waiting messages": await end(message, message.state == "waiting", **failed),
        "unsent replies": await end(message, message.state == "queued", **failed),
        "unsent parts": await end(part, may_become(part, "failed"), state="failed", failure_code=REASON),
        # No pane is left, so what a delivery was writing to has ended.
        "chat reservations": await end(held, held.holder_kind == "chat", held.released_at.is_(None),
                                       released_at=now, release_reason="session_ended"),
    }
    # Nobody knows how far these came. A start of the controller gives them the same end.
    cut_off = (await db.scalars(select(message.id).where(message.state == "delivering"))).all()
    for message_id in cut_off:
        await end_delivery(db, message_id, delivered=False, paste_started=True, now=now)
    ended["deliveries"] = len(cut_off)
    if await connection.run_sync(lambda sync: inspect(sync).has_table("conversation_connectors")):  # with WhatsApp
        connector = table("conversation_connectors", column("revoked_at", DateTime))
        ended["connectors"] = await end(connector, connector.c.revoked_at.is_(None), revoked_at=now)
    await forget_cached_summaries(db)
    ended["cached summaries"] = before - await db.scalar(cached)
    if any(ended.values()):
        await record_event(
            db, event_kind="conversation.closed_for_downgrade", source="downgrade_command", occurred_at=now,
            actor=derive_actor(actor_kind="system"), action_outcome="applied",
            sanitized_reason=" ".join(f"{name.replace(' ', '_')}={number}" for name, number in ended.items()))
    return ended


def _owner(folder: Path) -> int:
    return os.lstat(folder).st_uid


def _move(command: list[str]) -> bool:
    return subprocess.run(command, capture_output=True).returncode == 0


def _move_folders(homes: Collection[Path], private: Collection[str]) -> tuple[int, list[str]]:
    """Move the Supervisors' project folders to where 4.6 does not look. It returns how many, and what is left to do."""
    from app.services.supervisor_sessions.private_folders import is_private_folder

    def found(projects: Path) -> list[Path]:
        try:
            return sorted(projects / name for name in os.listdir(projects) if is_private_folder(name, private))
        except FileNotFoundError:
            return []

    moved, left = 0, []
    for home in homes:
        projects, target = home / ".claude" / "projects", home / ".claude" / FOLDER
        try:
            foreign: dict[int, list[list[str]]] = {}
            for folder in found(projects):
                commands = [["install", "-d", "-m", "0700", "--", str(target)],
                            # A folder of an earlier way back keeps its place under a number.
                            ["mv", "--backup=numbered", "-T", "--", str(folder), str(target / folder.name)]]
                if (owner := _owner(folder)) != os.geteuid():
                    foreign.setdefault(owner, commands[:1]).append(commands[1])
                elif all(_move(command) for command in commands):
                    moved += 1
            others = sum(len(commands) - 1 for commands in foreign.values())
            if len(found(projects)) > others:
                left.append("Some folders of this user could not be moved.")
        except OSError as error:
            left.append(f"A folder with projects cannot be read ({type(error).__name__}): {projects}")
            if isinstance(error, PermissionError):  # With separate users, Synth City sets no permission there.
                user = _user_name(os.geteuid())
                left += [f"  While the controller is stopped, an administrator gives the user {user} access to list "
                         "and pass through this folder, and only to pass through the folders above it.",
                         "  Then run this command again. It moves the folders, or prints the commands that move them.",
                         "  Remove that access after the command says FINISHED."]
            continue
        for owner, commands in foreign.items():
            left.append("The administrator must run this, because the folders belong to another user:")
            left += [f"  sudo -u {shlex.quote(_user_name(owner))} {shlex.join(command)}" for command in commands]
    return moved, left


def _delete_images(database: str | URL, layout: InstallationLayout) -> tuple[int, list[str]]:
    """Delete the chat images of this database. It returns how many, and what is left to do."""
    from app.services.conversation.images import delete_all, image_folder

    if (folder := image_folder(database, layout)) is None:
        return 0, []  # such a database never had images
    try:
        deleted, left = delete_all(folder)
    except OSError as error:
        return 0, [f"The folder with chat images cannot be used ({type(error).__name__}): {folder.path}"]
    return deleted, [f"Not every chat image could be deleted. This folder must be empty: {folder.path}"] if left else []


async def _close(settings, layout: InstallationLayout, homes: Collection[Path]) -> int:
    database = dependencies._database(settings, write=True)
    from app.services.supervisor_sessions.private_folders import supervisor_project_folders

    engine = _engine(database)
    connection = engine.connect()
    try:
        try:
            await connection.start()
        except Exception as error:
            raise _Refused(f"The database cannot be opened alone ({type(error).__name__}). Stop the controller, and "
                           "everything else that uses the database.") from None
        # Its commit is a real one: nothing began a transaction on the connection before.
        async with AsyncSession(connection, autoflush=False, expire_on_commit=False) as db:
            await _check_nobody_uses_it(db)
            await _check_supervisors(db)
            private = await supervisor_project_folders(db)
            ended = await _end_everything(db, datetime.now(UTC).replace(tzinfo=None))
            await _check_nobody_uses_it(db)
            await db.commit()
        print("Ended: " + ", ".join(f"{name} {number}" for name, number in ended.items()) + ".")
        # The connection is still open, and with it the lock of an SQLite file.
        moved, left = _move_folders(homes, private)
        deleted, images_left = _delete_images(database, layout)
    finally:
        if connection.sync_connection is not None:
            await connection.close()
        await engine.dispose()
    print(f"Moved folders: {moved}. Deleted chat images: {deleted}.")
    if left := left + images_left:
        print(*left, sep="\n")
        print("NOT FINISHED. Keep the controller stopped, do the steps above, and run this command again.")
        return 1
    print("FINISHED: chat is closed. Do not start 4.7 again before you go back.")
    return 0


def main() -> int:
    try:
        settings = sign_in._settings()
        layout, homes = _homes(settings)
        with _no_start(settings):
            return asyncio.run(_close(settings, layout, homes))
    except (_Refused, dependencies._Refused, sign_in._Refused) as refusal:
        print(f"REFUSED: {refusal} {_AGAIN}", file=sys.stderr)
    except Exception as error:  # Only the type. The error of a database can quote the text.
        print(f"NOT FINISHED: the command failed ({type(error).__name__}). Keep the controller stopped, and run it "
              "again.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
