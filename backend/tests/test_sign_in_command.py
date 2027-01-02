"""`synth-city sign-in` and `--end-all`, run as a person runs them: the real script, a real start's database (SI-A4b).

A code reaches only the pseudo-terminal of a test. No assertion compares or prints one: a failure shows a bool.
"""

import json
import os
import pty
import pwd
import re
import shutil
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import database, upgrade_bootstrap as upgrade
from app.cli import sign_in
from app.config import settings
from app.models.database import FactoryAuditEvent, FactoryUser, SigninAttempt, UserSession
from app.services import access_revocation, local_signin
from app.services.bridge_terminal_tokens import TicketPrincipal
from app.services.github_signin import SigninError
from app.services.user_sessions import create_session

pytestmark = pytest.mark.invariant

BACKEND = Path(__file__).resolve().parents[1]
PYTHONPATH = os.pathsep.join(filter(None, (str(BACKEND), os.environ.get("PYTHONPATH"))))
ON = "SIGNIN_REQUIRED=true\n"
OLD_VALUE = "synthetic-value-of-an-old-setting"
START_FIRST = "Start the controller of this version first"
LINK = re.compile(r"^http://localhost:(\d+)/sign-in#code=([A-Za-z0-9_-]{32})$", re.M)
START = """
import asyncio
from app.database import engine, init_db
async def start():
    await init_db()
    await engine.dispose()
asyncio.run(start())
"""
# Code that runs before the command's main().
AS_ANOTHER_USER = "import os; os.geteuid = lambda: 4242\n"
RECORD = """
import atexit, pathlib, sys
started = []
new_process = ("subprocess.Popen", "os.exec", "os.posix_spawn", "os.fork")
sys.addaudithook(lambda name, _: started.append(name) if name in new_process else None)
atexit.register(lambda: pathlib.Path("../record").write_bytes(repr(started).encode() + b"".join(
    pathlib.Path("/proc/self", name).read_bytes() for name in ("cmdline", "environ"))))
"""


class Installation:
    def __init__(self, root):
        self.root, self.backend, self.home = root, root / "backend", root / "home"
        self.database = self.backend / upgrade.NEW_NAME

    def configure(self, text):
        (self.backend / ".env").write_text(text, encoding="utf-8")

    def run(self, *args, terminal=True, first=None):
        """Return the exit code, stdout and stderr. ``first`` is code that runs before the module's main()."""
        command = ["bash", str(self.root / "scripts/synth-city"), "sign-in", *args]
        cwd = self.home
        if first is not None:
            main = f"{first}\nfrom app.cli.sign_in import main\nraise SystemExit(main({list(args)!r}))"
            command, cwd = [sys.executable, "-c", main], self.backend
        ours, theirs = pty.openpty() if terminal else os.pipe()
        try:
            process = subprocess.Popen(
                command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=theirs, stderr=subprocess.PIPE, env=self.env())
        finally:
            os.close(theirs)
        output = b""
        with os.fdopen(ours, "rb", buffering=0) as stream:
            try:
                while chunk := stream.read(4096):
                    output += chunk
            except OSError:  # a closed pseudo-terminal
                pass
        error = process.communicate(timeout=60)[1]
        return process.returncode, output.decode().replace("\r\n", "\n"), error.decode()

    def env(self):
        return {"PATH": os.defpath, "HOME": str(self.home), "PYTHONPATH": PYTHONPATH, "PYTHONDONTWRITEBYTECODE": "1"}

    def files(self):
        """Every file but the index of the write-ahead log, which SQLite also changes for a reader."""
        return {str(path.relative_to(self.root)): path.read_bytes()
                for path in sorted(self.root.rglob("*")) if path.is_file() and not path.name.endswith("-shm")}

    def rows(self, statement):
        connection = sqlite3.connect(self.database)
        try:
            with connection:
                return connection.execute(statement).fetchall()
        finally:
            connection.close()


def prepare(root):
    (root / "scripts").mkdir(parents=True)
    (root / "backend").mkdir()
    (root / "home").mkdir()
    shutil.copyfile(BACKEND.parent / "scripts/synth-city", root / "scripts/synth-city")
    (root / "backend/venv").symlink_to(sys.prefix, target_is_directory=True)
    installation = Installation(root)
    installation.configure(ON)
    return installation


@pytest.fixture(scope="module")
def started(tmp_path_factory):
    """The files that a first start of the controller leaves after a clean stop."""
    installation = prepare(tmp_path_factory.mktemp("started") / "factory")
    start(installation)
    return installation


def start(installation):
    process = subprocess.run(
        [sys.executable, "-c", START],
        cwd=installation.backend, env=installation.env(), capture_output=True, text=True, timeout=120)
    assert process.returncode == 0, process.stderr[-2000:]


@pytest.fixture
def factory(started, tmp_path):
    shutil.copytree(started.root, tmp_path / "factory", symlinks=True)
    return Installation(tmp_path / "factory")


@pytest.fixture
def new_factory(tmp_path):
    return prepare(tmp_path / "factory")


@pytest_asyncio.fixture
async def maker(factory):
    engine = create_async_engine(f"sqlite+aiosqlite:///{factory.database}")
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def refused(result, exit_code, message):
    code, output, error = result
    assert code == exit_code
    assert output == ""
    assert message in error
    assert "Traceback" not in error


def printed_code(result):
    """The code, after the check that it is in the link and alone on one line, and nowhere else."""
    exit_code, output, error = result
    assert exit_code == 0
    links = LINK.findall(output)
    assert len(links) == 1, "no link, or more than one"
    port, code = links[0]
    only_twice = output.count(code) == 2 and output.splitlines().count(code) == 1 and code not in error
    assert only_twice, "the code is not exactly in the link and on its own line"
    return port, code


@pytest.mark.asyncio
@pytest.mark.parametrize(("extra", "args", "port"), [
    ("", (), str(settings.port)), ("PORT=8123\n", (), "8123"), ("PORT=8123\n", ("--port", "5173"), "5173"),
    # An old line in .env, and no GitHub setting.
    ("SIGNIN_REQUIRED=false\n", (), str(settings.port)), (f"SIGNIN_REQUIRED={OLD_VALUE}\n", (), str(settings.port)),
])
async def test_the_printed_code_signs_in_the_first_admin(factory, maker, extra, args, port):
    # DEBUG logs every SQL statement: the code must not be in that log either.
    factory.configure(f"DEBUG=true\n{extra}")
    result = factory.run(*args)
    shown_port, code = printed_code(result)
    assert shown_port == port
    old_value_shown = OLD_VALUE in result[1] + result[2]
    assert not old_value_shown
    async with maker() as db:
        _, user = await local_signin.redeem_local_code(db, code, "browser", False, "fixture")
    assert user.is_bootstrap


def test_the_code_is_only_on_the_terminal(factory):
    _, code = printed_code(factory.run(first=RECORD))
    record = (factory.root / "record").read_bytes()
    assert record.startswith(b"[]"), "the command started a process"
    leaks = [name for name, content in factory.files().items() if code.encode() in content]
    assert leaks == []
    assert len(factory.rows("SELECT id FROM signin_attempts")) == 1


def test_without_a_terminal_no_code_is_made(factory):
    before = factory.files()
    refused(factory.run(terminal=False), 3, "only in a terminal")
    assert factory.files() == before


@pytest.mark.parametrize("args", [
    ("--port", "0"), ("--port", "65536"), ("--port", "private"), ("--end-all", "--port", "1"), ("private",)])
def test_wrong_arguments_are_not_repeated(args, capsys):
    assert sign_in.main(list(args)) == 3
    assert "private" not in capsys.readouterr().err


def test_the_script_lists_the_command(new_factory):
    process = subprocess.run(["bash", str(new_factory.root / "scripts/synth-city"), "--help"],
                             env=new_factory.env(), capture_output=True, text=True, timeout=30)
    assert process.returncode == 0
    assert "synth-city sign-in [--port N | --end-all]" in process.stdout


@pytest.mark.parametrize("args", [(), ("--end-all",)])
@pytest.mark.parametrize("case", ["another user", "no database", "no table", "no column", "early v4.7", "no admin",
                                  "log without its index", "current under the old name"])
def test_a_refusal_changes_nothing(factory, case, args):
    first, message = None, START_FIRST
    if case == "another user":
        owner = pwd.getpwuid(os.geteuid()).pw_name
        first, message = AS_ANOTHER_USER, f"sudo -u '{owner}' bash scripts/synth-city sign-in"
    elif case == "no database":
        factory.database.unlink()
    elif case == "no table":
        factory.rows("DROP TABLE signin_attempts")
    elif case == "no column":
        factory.rows("ALTER TABLE user_sessions DROP COLUMN remembered")
    elif case == "early v4.7":  # a build of v4.7 from before a phone could control a Supervisor
        factory.rows("ALTER TABLE user_sessions DROP COLUMN supervisor_control")
    elif case == "no admin":
        factory.rows("UPDATE factory_users SET is_bootstrap = 0")
    elif case == "log without its index":
        Path(f"{factory.database}-wal").write_bytes(b"")
    else:  # a restored copy, for example: the next start of the controller moves it
        old = factory.database.rename(factory.backend / upgrade.OLD_NAME)
        factory.configure(f"{ON}DATABASE_URL=sqlite+aiosqlite:///{old}\n")
        message = "still has to move files"
    before = factory.files()
    refused(factory.run(*args, first=first), 2, message)
    # The set of files too: a read-only open of an idle database would leave two more.
    assert factory.files() == before
    assert not list(factory.backend.glob("*-shm"))


@pytest.mark.parametrize("configured", ["default", "old name", "own path"])
def test_an_older_installation_is_not_moved(new_factory, configured):
    """The controller moves these files at its first start. This command must not do it for the controller."""
    path = new_factory.backend / upgrade.OLD_NAME
    if configured == "own path":
        path = new_factory.root / "own.db"
    if configured != "default":
        new_factory.configure(f"{ON}DATABASE_URL=sqlite+aiosqlite:///{path}\n")
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE user_sessions (id INTEGER PRIMARY KEY)")
    connection.close()
    for name in ("backups/keep.zip", "bridge-attachments/keep.png"):
        kept = new_factory.home / upgrade.OLD_HOME / name
        kept.parent.mkdir(parents=True)
        kept.write_bytes(b"kept")
    before = new_factory.files()
    refused(new_factory.run(), 2, START_FIRST)
    refused(new_factory.run("--end-all", terminal=False), 2, START_FIRST)
    assert new_factory.files() == before


PENDING = ("home folder", "home journal", "references", "attachment setting", "attachment binding", "database journal",
           "old database", "database binding", "unreadable record")


@pytest.mark.parametrize("args", [(), ("--end-all",)])
@pytest.mark.parametrize("kind", PENDING)
def test_a_pending_move_is_left_to_the_controller(factory, kind, args):
    """The database is current, but the import of the application would still move or change a file."""
    old_home, old_database = factory.home / upgrade.OLD_HOME, factory.backend / upgrade.OLD_NAME
    record = factory.home / upgrade.NEW_HOME / upgrade.BINDING_NAME
    identity, resources = str(uuid.uuid4()), {}
    if kind == "home folder":
        for name in ("backups/keep.zip", "bridge-attachments/keep.png"):
            (old_home / name).parent.mkdir(parents=True)
            (old_home / name).write_bytes(b"kept")
    elif kind == "home journal":
        (factory.home / f"{upgrade.HOME_JOURNAL_PREFIX}{identity}.json").write_text("{}")
    elif kind == "references":
        (factory.home / f"{upgrade.HOME_JOURNAL_PREFIX}{identity}.references.json").write_text("{}")
    elif kind == "attachment setting":
        factory.configure(f"{ON}BRIDGE_ATTACHMENT_DIR={old_home}/bridge-attachments\n")
    elif kind == "attachment binding":
        resources["attachments"] = {"old_path": f"{old_home}/bridge-attachments",
                                    "new_path": str(record.parent / "bridge-attachments")}
    elif kind == "database journal":
        (factory.backend / f"{upgrade.JOURNAL_PREFIX}{identity}.json").write_text("{}")
    elif kind == "old database":
        old_database.write_bytes(b"")
    elif kind == "database binding":  # backend/.env has named the new file since the last start
        resources["database"] = {"old_path": str(old_database), "new_path": str(factory.database)}
    if resources or kind == "unreadable record":
        record.parent.mkdir(exist_ok=True)
        for entry in resources.values():
            entry.update(journal_id=identity, state="active")
        record.write_text(json.dumps({"version": 1, "resources": resources}) if resources else "{")
    before = factory.files()
    hint = "" if kind == "unreadable record" else ", then run this command again. If it says this again, see"
    refused(factory.run(*args), 2, START_FIRST + hint)
    assert factory.files() == before


@pytest.mark.parametrize("names_old_files", [False, True])
def test_an_installation_that_the_controller_has_moved_works(started, new_factory, names_old_files):
    """A real start moves the old files. backend/.env can still name them: the controller follows its own record."""
    old_home, old_database = new_factory.home / upgrade.OLD_HOME, new_factory.backend / upgrade.OLD_NAME
    if names_old_files:
        new_factory.configure(f"{ON}DATABASE_URL=sqlite+aiosqlite:///{old_database}\n"
                              f"BRIDGE_ATTACHMENT_DIR={old_home}/bridge-attachments\n")
    shutil.copyfile(started.database, old_database)
    for name in ("backups/keep.zip", "bridge-attachments/keep.png"):
        (old_home / name).parent.mkdir(parents=True)
        (old_home / name).write_bytes(b"kept")
    refused(new_factory.run(), 2, START_FIRST)
    start(new_factory)
    assert not old_home.exists()
    assert not old_database.exists()
    before = new_factory.files()
    printed_code(new_factory.run())
    after = new_factory.files()
    database = f"backend/{upgrade.NEW_NAME}"
    assert after | {database: b""} == before | {database: b""}


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_unreadable_settings_name_the_right_user(factory):
    (factory.backend / ".env").chmod(0)
    refused(factory.run(), 2, "as the user that runs the controller")


def test_a_settings_error_does_not_show_the_value(factory):
    factory.configure(f"{ON}PORT=private-value\n")
    result = factory.run()
    refused(result, 2, "settings cannot be read")
    assert "private-value" not in result[2]


@pytest.mark.asyncio
async def test_end_all_from_another_process(factory, maker, monkeypatch):
    """The database is open here, as in a running controller. One sweep then closes the live terminal."""
    monkeypatch.setattr(database, "AsyncSessionLocal", maker)
    async with maker.begin() as db:
        other = FactoryUser(display_name="Other admin", role="admin", github_login="other")
        db.add(other)
        await db.flush()
        first = await db.scalar(select(FactoryUser.id).where(FactoryUser.is_bootstrap))
        for user_id in (first, first, other.id):
            await create_session(db, user_id, "browser", None, method="github")
    _, code = printed_code(factory.run())
    async with maker() as db:
        mine, _, theirs = await db.scalars(select(UserSession.id).order_by(UserSession.id))
    close = {}
    for user_id, session_id in ((first, mine), (other.id, theirs)):
        close[session_id] = AsyncMock()
        access_revocation.register(access_revocation.LiveConnection(
            f"command-{session_id}", TicketPrincipal(user_id, session_id, False), "fixture:0.0", 12, "34", True,
            close[session_id]))
    try:
        await access_revocation.drain()
        exit_code, output, _ = factory.run("--end-all", terminal=False)
        assert exit_code == 0
        assert "first admin: 2." in output
        assert "within 10 seconds" in output
        close[mine].assert_not_awaited()
        assert await access_revocation.recheck() == 1
        close[mine].assert_awaited_once_with("access_ended")
        close[theirs].assert_not_awaited()
    finally:
        for session_id in close:
            access_revocation.unregister(f"command-{session_id}")
    async with maker() as db:
        with pytest.raises(SigninError, match="local_code_invalid"):
            await local_signin.redeem_local_code(db, code, "browser", False, "fixture")
        assert await db.scalar(select(SigninAttempt.id)) is None
        event = (await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "user_signed_out_everywhere"))).one()
        assert (event.actor_kind, event.source, event.sanitized_reason) == (
            "system", "sign_in_command", "ended_sessions=2")


@pytest.mark.asyncio
async def test_a_failed_audit_event_ends_nothing(factory, maker, monkeypatch):
    async with maker() as db:
        first = await db.scalar(select(FactoryUser.id).where(FactoryUser.is_bootstrap))
        await create_session(db, first, "browser", None, method="github")
        await db.commit()
        monkeypatch.setattr("app.services.factory_audit_service.record_event", AsyncMock(side_effect=RuntimeError))
        with pytest.raises(RuntimeError):
            await sign_in._end_all(db, first)
    async with maker() as db:
        assert (await db.scalars(select(UserSession.revoked_at))).all() == [None]


@pytest.mark.asyncio
@pytest.mark.skipif(not os.environ.get("SYNTH_CITY_TEST_POSTGRES_URL"),
                    reason="Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated PostgreSQL database")
async def test_on_postgresql(new_factory):
    """An empty database is refused and stays empty. After a first start the command works."""
    server = create_async_engine(os.environ["SYNTH_CITY_TEST_POSTGRES_URL"], isolation_level="AUTOCOMMIT")
    name = f"sign_in_{uuid.uuid4().hex}"
    url = server.url.set(database=name)
    engine = create_async_engine(url)
    async with server.connect() as connection:
        await connection.execute(text(f"CREATE DATABASE {name}"))
    try:
        new_factory.configure(f"{ON}DATABASE_URL={url.render_as_string(hide_password=False)}\n")
        refused(new_factory.run(), 2, START_FIRST)
        async with engine.connect() as connection:
            assert await connection.run_sync(lambda sync: inspect(sync).get_table_names()) == []
        start(new_factory)
        _, code = printed_code(new_factory.run())
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            _, user = await local_signin.redeem_local_code(db, code, "browser", False, "fixture")
            assert user.is_bootstrap
        exit_code, output, _ = new_factory.run("--end-all", terminal=False)
        assert exit_code == 0
        assert "first admin: 1." in output
    finally:
        await engine.dispose()
        async with server.connect() as connection:
            await connection.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
        await server.dispose()


def test_guarded_code_issuer_does_not_print(factory):
    script = (
        "import asyncio; from app.cli.sign_in import _settings, issue_code; "
        "from app.cli.local_session import _local_instance; "
        "settings = _settings(); expected = asyncio.run(_local_instance(settings)); "
        "code = asyncio.run(issue_code(settings, expected_instance_id=expected)); assert len(code) == 32"
    )
    process = subprocess.run([sys.executable, "-c", script], cwd=factory.backend, env=factory.env(),
                             capture_output=True, text=True, timeout=60)
    assert process.returncode == 0
    assert (not process.stdout and not process.stderr)
    before = factory.rows("SELECT handle_sha256 FROM signin_attempts")
    assert len(before) == 1
    # The previously checked instance differs. Do not replace the earlier code.
    script = """
import asyncio
from uuid import UUID
from app.cli.sign_in import _Refused, _settings, issue_code
try:
    asyncio.run(issue_code(_settings(), expected_instance_id=UUID(int=1)))
except _Refused:
    pass
else:
    raise AssertionError("Accepted a different database")
"""
    process = subprocess.run([sys.executable, "-c", script], cwd=factory.backend, env=factory.env(),
                             capture_output=True, text=True, timeout=60)
    assert process.returncode == 0
    assert (not process.stdout and not process.stderr)
    assert factory.rows("SELECT handle_sha256 FROM signin_attempts") == before
