"""CV-R15: the command that closes chat before a factory goes back to 4.6. Each test has its own home and SQLite file.

PostgreSQL is not run: its two checks get their answers from the test.
"""
import asyncio
import os
import pwd
import shlex
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from app.config import settings
from app.models.base import configure_sqlite_connection
from app.models.database import SessionCache, SupervisorWriterReservation
from app.services.conversation import close_for_downgrade as command, images, links
from app.services.installation import layout
from app.services.supervisor_sessions import private_folders
from app.services.supervisor_sessions.tmux import PaneProbe
from app.upgrade_bootstrap import reference_phase_lock
from tests.conversation.conftest import ACTOR, NOW
from tests.conversation.test_link_authority import (  # noqa: F401 - a fixture
    BEFORE, OTHER_LINK, act, add_codes, add_session, chat, factory, resolved,
)

pytestmark = pytest.mark.asyncio

BACKEND = Path(__file__).resolve().parents[2]
START = "import asyncio, app.database as d; asyncio.run(d.init_db())"
CONNECTORS = "CREATE TABLE conversation_connectors (id INTEGER PRIMARY KEY, token_sha256 TEXT, revoked_at DATETIME)"
PANES = PaneProbe.panes  # `stopped` replaces it
CHATS = (1, 2, OTHER_LINK)  # each has a message, a reply and a confirmation in every state


@pytest_asyncio.fixture
async def stopped(factory, tmp_path, monkeypatch, capsys, caplog):  # noqa: F811
    """A stopped factory with chat of every kind. ``await stopped.run()`` returns the exit code and all output."""
    engine = factory.kw["bind"]
    if engine.dialect.name != "sqlite":
        pytest.skip("The command opens the SQLite file of this test")
    home, file, user = tmp_path / "home", tmp_path / "chat.db", pwd.getpwuid(os.geteuid()).pw_name
    projects, checkout = home / ".claude" / "projects", tmp_path / "supervisors" / str(ACTOR)
    folder = private_folders.claude_project_folder(checkout)
    for name in (folder, f"{folder}-docs", "-work-other"):
        (projects / name).mkdir(parents=True)
        (projects / name / "s.jsonl").write_text(name)
    codes = await add_codes(factory)
    running = await add_session(factory, state="running", checkout_path=str(checkout))
    ended = await add_session(factory, state="stopped", ended_at=NOW)
    async with factory.begin() as db:
        db.add_all([SupervisorWriterReservation(supervisor_session_id=session, holder_kind=kind, holder_ref="r",
                                                acquired_at=NOW, heartbeat_at=NOW)
                    for session, kind in ((running, "chat"), (ended, "terminal"))])
        db.add_all([SessionCache(session_id=name, project_folder=name, project_name=name, summary="secret words",
                                 modified_at=NOW, size_bytes=1, total_messages=1, total_tool_calls=0, file_hash="x")
                    for name in (folder, f"{folder}-docs", "-work-other")])
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{file}")
    monkeypatch.setattr(PaneProbe, "panes", lambda _: {})
    result = layout._derived_layout().model_copy(update={"controller_user": user, "agent_user": user})
    monkeypatch.setattr(layout, "load_layout", lambda: layout.LayoutResult(result, "derived", None, []))

    def sql(statement):
        with closing(sqlite3.connect(file)) as db, db:
            return db.execute(statement).fetchall()

    def state():
        """Everything in the database and in the home folder, without the files of locks."""
        tables = [name for name, in sql("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        return {name: sql(f"SELECT * FROM {name}") for name in tables}, sorted(
            str(path) for path in home.rglob("*") if not path.name.endswith(".lock"))

    async def run():
        await engine.dispose()  # the test's own connections
        code = await asyncio.to_thread(command.main)
        text = "".join(capsys.readouterr())
        # In every test: no chat text, chat id or code.
        for private in ("secret words", "T1:A1", " D1", *codes.values()):
            assert private not in text + caplog.text
        return code, text

    sql("UPDATE conversation_links SET removed_at = '2026-12-01 00:00:00' WHERE id = 3")  # its messages were left
    await engine.dispose()
    return SimpleNamespace(run=run, sql=sql, state=state, home=home, file=file, projects=projects, folder=folder,
                           moved=home / ".claude" / command.FOLDER, layout=result, codes=codes,
                           pane={f"synth-supervisor-{ACTOR}-{running}": [("%1", 1)]})


def start_a_controller(stopped) -> subprocess.CompletedProcess:
    """The real start of another process, up to a database that is ready. Not in backend/: a .env there is not ours."""
    environment = {name: value for name, value in os.environ.items() if name in ("PATH", "LANG")}
    return subprocess.run(
        [sys.executable, "-B", "-c", START], cwd=stopped.home, capture_output=True, text=True, timeout=60,
        env=environment | {"HOME": str(stopped.home), "PYTHONPATH": str(BACKEND), "DATABASE_URL": settings.database_url})


async def test_everything_is_ended_in_one_transaction(factory, stopped, monkeypatch):  # noqa: F811
    stopped.sql(CONNECTORS)
    stopped.sql("INSERT INTO conversation_connectors VALUES (1, 'live', NULL), (2, 'old', '2026-12-01 00:00:00')")
    before = stopped.state()

    async def fails(_):
        raise RuntimeError("secret words")

    with monkeypatch.context() as broken:  # the last step: nothing before it may stay
        broken.setattr(private_folders, "forget_cached_summaries", fails)
        assert (await stopped.run())[0] == 2
    assert stopped.state() == before

    assert (await stopped.run())[0] == 0
    for number in CHATS:
        assert await chat(factory, number) == {
            **BEFORE, "messages": ["failed", "may_not_have_arrived", "failed"], "parts": ["sent", "failed", "failed"],
            "confirmations": ["cancelled"] * 4 + ["claimed"], "reasons": {command.REASON}}
    assert stopped.sql("SELECT id, removed_reason FROM conversation_links") == [
        (1, command.REASON), (2, command.REASON), (OTHER_LINK, None)]
    assert stopped.sql("SELECT id FROM conversation_link_codes WHERE cancelled_at IS NULL") == []
    assert stopped.sql("SELECT holder_kind FROM supervisor_writer_reservations WHERE released_at IS NULL") == [
        ("terminal",)]
    assert stopped.sql("SELECT id FROM conversation_connectors WHERE revoked_at IS NULL") == []
    [(recorded,)] = stopped.sql(
        "SELECT sanitized_reason FROM factory_audit_events WHERE event_kind = 'conversation.closed_for_downgrade'")
    assert recorded == ("links=2 codes=4 confirmations=12 waiting_messages=3 unsent_replies=3 unsent_parts=6 "
                        "chat_reservations=1 deliveries=3 connectors=1 cached_summaries=2")


@pytest.mark.parametrize("found", [
    "open connection", "start lock", "session", "session before the commit", "no answer", "other user", "no layout",
    "postgres test instance", "postgres other home",
])
async def test_refuses_while_the_controller_runs(stopped, monkeypatch, found):
    """Also when nobody can tell. Every refusal comes before the first change that stays."""
    before = stopped.state()
    connection = lock = None
    if found == "open connection":  # as in the pool of a controller, between two requests
        connection = sqlite3.connect(stopped.file)
        configure_sqlite_connection(connection)
        connection.execute("SELECT count(*) FROM factory_users").fetchall()
    elif found == "start lock":
        lock = reference_phase_lock(settings.database_url)
        lock.__enter__()
    elif found in ("session", "session before the commit", "no answer"):
        answers = iter({"session": [1], "session before the commit": [0, 1], "no answer": [None]}[found])

        async def other_sessions(_):
            return next(answers)

        monkeypatch.setattr(command, "_other_sessions", other_sessions)
    elif found == "other user":
        stopped.layout.controller_user = "somebody-else"
    elif found == "no layout":
        monkeypatch.setattr(layout, "load_layout", lambda: layout.LayoutResult(stopped.layout, "file", None, ["x"]))
    else:
        monkeypatch.setattr(settings, "database_url", "postgresql+asyncpg://nobody@invalid.example/none")
        monkeypatch.setattr(settings, "test_instance", found == "postgres test instance")
    try:
        code, text = await stopped.run()
    finally:
        if connection:
            connection.close()
        if lock:
            lock.__exit__(None, None, None)
    assert (code, text.startswith("REFUSED: ")) == (2, True)
    assert stopped.state() == before


async def test_a_second_look_at_postgres_is_a_new_one():
    """PostgreSQL repeats its first answer inside a transaction, unless it is told to look again."""
    class Database:
        asked = []

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        async def execute(self, statement):
            self.asked.append(str(statement))

        async def scalar(self, statement):
            await self.execute(statement)
            return 1

    assert await command._other_sessions(Database()) == 1
    assert [("clear_snapshot" in sql, "pg_stat_activity" in sql) for sql in Database.asked] == [
        (True, False), (False, True)]


@pytest.mark.parametrize("panes", ["alive", "unknown"])
async def test_refuses_while_a_supervisor_runs(stopped, monkeypatch, panes):
    before = stopped.state()

    def answer(_):
        if panes == "unknown":
            raise OSError
        return stopped.pane

    monkeypatch.setattr(PaneProbe, "panes", answer)
    code, text = await stopped.run()
    assert (code, "Supervisor" in text) == (2, True)
    assert stopped.state() == before


@pytest.mark.parametrize(("listed", "expected"), [((0, "", ""), 0), ((0, "$1\n", ""), 2), ((1, "", ""), 2)])
async def test_a_tmux_server_that_runs_without_sessions(stopped, monkeypatch, listed, expected):
    """#3570: the Supervisors' server of a dedicated factory stays up. Only a clear answer proves that it is empty."""
    answers = {"list-panes": (1, "", "no current target\n"), "list-sessions": listed,
               "--probe-socket-state": (0, "present\n", "")}
    before = stopped.state()
    monkeypatch.setattr(PaneProbe, "_run", lambda _, *args: subprocess.CompletedProcess(args, *answers[args[0]]))
    monkeypatch.setattr(PaneProbe, "panes", PANES)
    code, text = await stopped.run()
    assert (code, "tmux did not answer" in text) == (expected, expected == 2)
    assert (stopped.state() == before) == (expected == 2)


async def test_a_controller_cannot_start_during_the_clean_up(stopped, monkeypatch):
    """A real start inside the transaction, and one between two moves. Both fail, and nothing waits.

    The lock of the file outlasts the commit too: a start without the first lock could not even read.
    """
    starts, forget, move = [], private_folders.forget_cached_summaries, command._move

    async def forget_and_start(db):
        await forget(db)
        starts.append(start_a_controller(stopped))

    def move_and_start(arguments):
        if arguments[0] == "mv" and len(starts) == 1:
            assert (stopped.projects / stopped.folder).exists()
            starts.append(start_a_controller(stopped))
            with pytest.raises(sqlite3.OperationalError, match="locked"), closing(
                    sqlite3.connect(stopped.file, timeout=0)) as reader:
                reader.execute("SELECT id FROM factory_users")
        return move(arguments)

    monkeypatch.setattr(private_folders, "forget_cached_summaries", forget_and_start)
    monkeypatch.setattr(command, "_move", move_and_start)
    assert (await stopped.run())[0] == 0
    for start in starts:
        assert (start.returncode, "upgrade in progress" in start.stderr) == (1, True), start.stderr[-300:]
    assert len(starts) == 2
    assert start_a_controller(stopped).returncode == 0


async def test_folders_are_moved_and_the_cache_is_empty(stopped):
    """An older folder of the same name, from an earlier way back, is kept."""
    older = stopped.moved / stopped.folder
    older.mkdir(parents=True)
    (older / "s.jsonl").write_text("older")
    code, text = await stopped.run()
    assert (code, "Moved folders: 2." in text, "FINISHED" in text) == (0, True, True)
    assert os.listdir(stopped.projects) == ["-work-other"]
    assert {path.name: (path / "s.jsonl").read_text() for path in stopped.moved.iterdir()} == {
        stopped.folder: stopped.folder, f"{stopped.folder}-docs": f"{stopped.folder}-docs",
        f"{stopped.folder}.~1~": "older"}
    assert stopped.moved.stat().st_mode & 0o777 == 0o700
    assert stopped.sql("SELECT session_id FROM session_cache") == [("-work-other",)]


async def test_foreign_owner_prints_the_command_and_is_not_finished(stopped, monkeypatch):
    monkeypatch.setattr(command, "_owner", lambda _: 4242)
    code, text = await stopped.run()
    assert (code, "NOT FINISHED" in text, (stopped.projects / stopped.folder).exists()) == (1, True, True)
    commands = [shlex.split(line) for line in text.splitlines() if line.startswith("  sudo ")]
    assert [line[:3] for line in commands] == [["sudo", "-u", "#4242"]] * 3
    for line in commands:  # what the administrator runs, without the change of the user
        subprocess.run(line[3:], check=True)
    assert stopped.moved.stat().st_mode & 0o777 == 0o700
    assert ((await stopped.run())[0], os.listdir(stopped.projects)) == (0, ["-work-other"])


async def test_a_projects_folder_that_cannot_be_read_is_not_finished(stopped, monkeypatch):
    def refuse(_):
        raise PermissionError

    monkeypatch.setattr(command.os, "listdir", refuse)
    code, text = await stopped.run()
    assert (code, "cannot be read" in text) == (1, True)
    # A step to do, or each further run says the same: who gets which access, and until when.
    for words in (f"the user {pwd.getpwuid(os.geteuid()).pw_name} access to list and pass through this folder",
                  "pass through the folders above it", "run this command again", "Remove that access"):
        assert words in text


async def test_second_run_changes_nothing(stopped):
    assert (await stopped.run())[0] == 0
    after = stopped.state()
    code, text = await stopped.run()
    assert (code, "links 0, codes 0, confirmations 0" in text, "Moved folders: 0." in text) == (0, True, True)
    assert stopped.state() == after


async def test_user_readded_afterwards_has_no_link(factory, stopped):  # noqa: F811
    """4.6 uses the same user row again and does not know the chat tables. Then 4.7 comes back."""
    await stopped.run()
    stopped.sql("UPDATE factory_users SET removed_at = '2026-12-27 00:00:00'")
    stopped.sql("UPDATE factory_users SET removed_at = NULL")

    assert [await resolved(factory, number) for number in (1, 2)] == ["link_removed"] * 2
    assert await act(
        factory, links.redeem_code, channel="slack", account_key="T1:A1", chat_key="D9", sender_key="U9",
        sender_alt_key=None, external_message_id="1", sent_at=NOW, text=stopped.codes[1, "slack"], content_kind="text",
        entry_method="typed", forwarded=False, edited=False, now=NOW) is None


@pytest.mark.parametrize("problem", [None, "a file stays", "a folder inside", "another mode"])
async def test_no_image_is_left(factory, stopped, monkeypatch, problem):  # noqa: F811
    """The folder that the controller uses is empty at the end, and the one of another database is as before."""
    address, copy = factory.kw["bind"].url, f"sqlite+aiosqlite:///{stopped.home}/copy.db"
    mine, other = (images.image_folder(each, stopped.layout).path for each in (address, copy))
    for folder in (mine, other):
        folder.mkdir(parents=True, mode=0o700)
        for name in (f"{'0' * 32}-1.png", ".half.part"):
            (folder / name).write_bytes(b"synthetic")
    unlink = os.unlink

    def refuse(name, **where):
        if name == ".half.part":
            raise PermissionError
        unlink(name, **where)

    with monkeypatch.context() as broken:
        if problem == "a file stays":
            broken.setattr(images.os, "unlink", refuse)
        elif problem == "a folder inside":
            (mine / "inside").mkdir()
        elif problem == "another mode":
            mine.chmod(0o755)
        code, text = await stopped.run()
    assert "-1.png" not in text and ".part" not in text
    if problem:
        assert (code, "NOT FINISHED" in text, str(mine) in text) == (1, True, True)
        if problem == "a folder inside":
            (mine / "inside").rmdir()
        mine.chmod(0o700)
        code, text = await stopped.run()
    assert (code, "FINISHED: chat is closed" in text, os.listdir(mine)) == (0, True, [])
    left = {None: 2, "a file stays": 1, "a folder inside": 0, "another mode": 2}[problem]
    assert f"Deleted chat images: {left}." in text
    assert sorted(os.listdir(other)) == [".half.part", f"{'0' * 32}-1.png"]


async def test_works_without_the_connector_table(stopped):
    code, text = await stopped.run()
    assert (code, "connectors" in text) == (0, False)
    assert stopped.sql("SELECT name FROM sqlite_master WHERE name = 'conversation_connectors'") == []


async def test_output_has_no_text_or_ids(stopped, monkeypatch):
    """``stopped.run`` looks for them in every test. Here the output is known, and the database quotes the text."""
    assert await stopped.run() == (0, (
        "Ended: links 2, codes 4, confirmations 12, waiting messages 3, unsent replies 3, unsent parts 6, "
        "chat reservations 1, deliveries 3, cached summaries 2.\nMoved folders: 2. Deleted chat images: 0.\n"
        "FINISHED: chat is closed. Do not start 4.7 again before you go back.\n"))

    async def fails(*_):
        raise RuntimeError("secret words D1")

    monkeypatch.setattr(command, "_end_everything", fails)
    assert await stopped.run() == (2, "NOT FINISHED: the command failed (RuntimeError). Keep the controller stopped, and "
                                "run it again.\n")
