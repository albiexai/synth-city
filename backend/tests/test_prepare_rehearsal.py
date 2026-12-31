"""CV-E1a: a copy of a factory's database is safe for the rehearsal. Every database here is a temporary file."""
import importlib.util
import io
import os
import shutil
import sqlite3
from contextlib import closing, redirect_stderr, redirect_stdout, suppress
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy import JSON, Boolean, DateTime, Float, Integer, String, Uuid, create_engine
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import app.database  # noqa: F401 - it defines one of the tables
import app.models.github_work_progress  # noqa: F401 - and this another
from app.api.v1.deps import _session_for_capability, require_current_mail_session
from app.config import settings
from app.models.base import Base
from app.models.database import MailAgentSession
from app.services import factory_maintainer, local_signin
from app.services.conversation import intake, links
from app.services.external_agent_mail_service import ExternalAgentMailAuthError, external_agent_mail_service
from app.services.github_signin import SigninError
from app.services.github_workspace_service import github_workspace_service
from app.services.supervisor_runner.store import report_authority
from app.services.user_sessions import resolve_session_identity
from app.upgrade_bootstrap import reference_phase_lock
from tests.upgrade.v461_fixture import build_v461_starts

BACKEND = Path(__file__).resolve().parents[1]
SCRIPT = BACKEND.parent / "scripts/spikes/chat-input/prepare_rehearsal.py"
spec = importlib.util.spec_from_file_location("prepare_rehearsal", SCRIPT)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)

NOW = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
REPOSITORY, OLD_PATH = "acme/app", "/srv/old/app"
OLD_TEXT, OLD_JSON = f"see {REPOSITORY} in {OLD_PATH}/docs", {"repository": REPOSITORY, "folder": OLD_PATH}
SECRET, CODE = "synthetic-secret", "link-7QK4M2XR"
HASH = sha256(SECRET.encode()).hexdigest()
SET, GONE = object(), object()
# What is alive in the copy, and what it must be afterwards.
ALIVE = {
    "agent_team_presets": {"autonomy_enabled": (1, 0), "dispatch_paused": (0, 1),
                           "github_publish_summaries_enabled": (1, 0), "parent_issue_url": (OLD_TEXT, None)},
    "team_github_scopes": {"enabled": (1, 0), "github_app_installation_id": (5, None)},
    "github_backlog_coordination": {"enabled": (1, 0)}, "github_issue_closures": {"completed_at": (None, SET)},
    "campaign_design_findings": {"publication": ("pending", GONE), "kind": ("differs", GONE)},
    "user_sessions": {"revoked_at": (None, SET)}, "signin_attempts": {"consumed_at": (None, GONE)},
    "supervisor_report_grants": {"digest": (HASH, GONE)},
    "mail_external_actors": {"token_hash": (HASH, "ended:1"), "revoked_at": (None, None)},
    "factory_maintainers": {"ended_at": (None, SET), "token_sha256": (HASH, HASH)},
    "maintainer_messages": {"text": ("Hello", GONE)},
    "mail_agent_sessions": {"closed_at": (None, SET), "capability_token_hash": (HASH, None),
                            "mailbox_status": ("connected", "offline"), "wake_enabled": (1, 0)},
    "conversation_links": {"removed_at": (None, SET)},
    "conversation_link_codes": {"used_at": (None, None), "cancelled_at": (None, SET)},
    "conversation_messages": {"state": ("waiting", "failed")}, "conversation_parts": {"state": ("sending", "failed")},
    "conversation_confirmations": {"state": ("open", "cancelled"), "cancelled_at": (None, SET)},
    "conversation_images": {"state": ("waiting", "failed")},
    "mail_messages": {"request_status": ("pending", "superseded")},
    "github_approval_requests": {"status": ("pending", "superseded")},
    "github_attempt_scope_revisions": {
        "status": ("active", "cancelled"), "previous_initial_ack_at": (NOW, None),
        "initial_ack_restored": (1, None),
    },
    "github_head_reviews": {"status": ("active", "superseded")},
    "github_revision_reviews": {"status": ("active", GONE)},  # with the watch that it belongs to
    "github_required_check_watches": {"completion_kind": (None, GONE)},
    "github_owner_observation_pauses": {"status": ("paused", "ended")},
    "campaign_pace_requests": {"status": ("due", "closed")}, "agent_pane_bindings": {"pane_pid": (4242, GONE)},
    "mail_pane_lifecycles": {"retired_at": (None, SET)},
    "supervisor_sessions": {"state": ("running", "stopped"), "ended_at": (None, SET), "pane_pid": (4242, None)},
    "supervisor_writer_reservations": {"released_at": (None, SET)},
    "managed_supervisor_runs": {"state": ("running", "exited"), "ended_at": (None, SET)},
    "agent_team_launches": {"status": ("running", "completed_with_errors")},
    "github_workspaces": {"lease_token": (SECRET, None), "leased_item_id": (1, None), "dispatchable": (1, 0)},
    "github_work_items": {"dispatch_status": ("dispatched", "cancelled"), "handoff_state": ("queued", None),
                          "retry_requested_at": (NOW, None), "summary_comment_id": (7, None)},
    "operations_findings": {"status": ("open", "resolved")},
    "host_monitoring_readings": {"source_key": ("old-disk", GONE)},
    "host_monitoring_mail_count_watermarks": {"stream": ("a" * 32, GONE), "sequence": (7, GONE)},
    "host_monitoring_levels": {"source_key": ("old-disk", GONE)},
    "host_monitoring_holds": {"disk_key": ("old-disk", GONE)},
    "host_monitoring_exceptions": {"disk_key": ("old-disk", GONE)},
    "host_monitoring_gaps": {"kind": ("controller_restart", GONE)},
    "host_monitoring_gap_teams": {"reminder": ("sent", GONE)},
}
# What the checks and the credentials of the application need. The rest of a row is made up.
VALUES = {
    "host_monitoring_policy": {"values": {"added_folders": [OLD_PATH], "hold_memory": False}},
    "agent_team_presets": {"supervisor_actor_id": 1, "supervisor_binding_source": "team", "supervisor_binding_version": 1},
    "factory_context_keys": {"key_kind": "team", "context_key": "k", "retired_at": None},
    "factory_users": {"role": "admin", "removed_at": None, "is_bootstrap": 1},
    "user_sessions": {"client": "browser", "token_sha256": HASH, "sign_in_method": "github"},
    "signin_attempts": {"handle_sha256": local_signin._digest("A" * 32), "flow": "local"},
    "mail_external_actors": {"browser_user_id": None, "browser_admission": None, "browser_session_id": None,
                             "kind": "supervisor"},
    "managed_supervisor_runs": {"run_id": "r", "specification": {"bindings": {"1": {"key": "k", "version": 1}}} | OLD_JSON},
    "supervisor_run_events": {"run_id": "r"}, "supervisor_report_grants": {"run_id": "r", "actor_generation": HASH},
    "conversation_link_codes": {"code_sha256": sha256(CODE.upper().encode()).hexdigest(), "channel": "slack"},
    "conversation_links": {"channel": "slack", "account_key": "T1", "chat_key": "D1", "sender_key": "U1"},
    "campaigns": {"status": "active"}, "mail_agent_sessions": {"cwd": "/"},
    "mail_team_members": {"participant_kind": "repo"}, "campaign_design_reviews": {"verdict": None},
    "campaign_upgrade_backfill": {"status": "none"}, "github_commit_status_history": {"required_state": "required"},
    "github_merge_attempts": {"status": "merged"},
    "github_workspaces": {"path": f"{OLD_PATH}/../dispatch-1", "released_at": None},
    "github_work_items": {"issue_number": 12, "issue_url": f"https://github.com/{REPOSITORY}/issues/12",
                          "milestone_replaced_at": None},
}


def value_of(table, column):
    """A value for every column. An old name and an old path are in each one that is changed or is history."""
    if column.name in VALUES.get(table.name, {}):
        return VALUES[table.name][column.name]
    if column.name in ALIVE.get(table.name, {}):
        return ALIVE[table.name][column.name][0]
    if column.foreign_keys:
        return 1
    if isinstance(column.type, DateTime):
        return NOW + timedelta(days=1) if "expires" in column.name else NOW
    if isinstance(column.type, (Boolean, Integer, Float)):
        return 1
    if isinstance(column.type, Uuid):
        return UUID(int=1)
    holds_old = column.name in script.HISTORY.get(table.name, "").split() or any(
        rule.table == table.name and rule.where is None and column.name in (rule.sets or [column.name]) for rule in script.RULES)
    if isinstance(column.type, JSON):
        return OLD_JSON if holds_old else ["opaque"]
    assert isinstance(column.type, String), column
    names = {"repo_owner": "acme", "repo_name": "app", "repository": REPOSITORY, "accepted_repository": REPOSITORY,
             "repo_path": OLD_PATH, "path": OLD_PATH, "cwd": OLD_PATH, "checkout_path": OLD_PATH}
    return names.get(column.name, OLD_TEXT if holds_old else "opaque")


def make(file):
    """One row in every table, with every column filled, and a second repository, project and workspace."""
    engine = create_engine(f"sqlite:///{file}")
    with engine.begin() as db:
        Base.metadata.create_all(db)
        for table in Base.metadata.tables.values():
            row = {column.name: value_of(table, column) for column in table.columns}
            second = {  # The team already watches the throwaway repository.
                "team_github_scopes": {"repo_owner": "throw", "repo_name": "away"},
                "projects": {"path": f"{OLD_PATH}/two"},
                "github_workspaces": {"path": f"{OLD_PATH}/two", "leased_item_id": None}}.get(table.name)
            for each in [row] + ([row | second | {"id": 2}] if second else []):
                db.execute(table.insert().values(**each))
        db.exec_driver_sql("CREATE TABLE deck_compat_migrations (name VARCHAR PRIMARY KEY, applied_at DATETIME NOT NULL)")
        assert db.exec_driver_sql("PRAGMA foreign_key_check").all() == []
    engine.dispose()
    return change(file, "PRAGMA journal_mode=WAL")


def read(file):
    """Every row of the database, by table and by its first column."""
    with closing(sqlite3.connect(file)) as db:
        db.row_factory = sqlite3.Row
        return {name: {row[0]: dict(row) for row in db.execute(f"SELECT * FROM {name}")} for name in script.TABLES}


def dump(file):
    with closing(sqlite3.connect(file)) as db:
        return list(db.iterdump())


def change(file, statement, *values):
    with closing(sqlite3.connect(file)) as db:
        db.execute(statement, values)
        db.commit()
    return file


def factory(filled, root, patch):
    """A copy, and ``run()``, which returns the exit code and all output. HOME and the configured file are temporary."""
    file, folder, configured = root / "copies/copy.db", root / "checkout", root / "factory/configured.db"
    for each in (file.parent, folder, configured.parent, root / "home"):
        each.mkdir()
    for each in (file, configured):
        shutil.copy(filled, each)
    patch.setenv("HOME", str(root / "home"))
    patch.chdir(BACKEND)
    patch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{configured}")

    def run(*options, database=file, repository="throw/away", root=folder):
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(output):
            code = script.main(["--database", str(database), "--repository", repository, "--checkout-root", str(root),
                                *options])
        return code, output.getvalue()

    return SimpleNamespace(run=run, file=file, folder=folder, configured=configured)


@pytest.fixture(scope="module")
def filled(tmp_path_factory):
    return make(tmp_path_factory.mktemp("filled") / "factory.db")


@pytest.fixture
def copy(filled, tmp_path, monkeypatch):
    return factory(filled, tmp_path, monkeypatch)


@pytest.fixture(scope="module")
def prepared(filled, tmp_path_factory):
    """The rows before and after one run, for the tests that only compare them."""
    with pytest.MonkeyPatch.context() as patch:
        copy = factory(filled, tmp_path_factory.mktemp("prepared"), patch)
        assert copy.run("--apply")[0] == 0
    return SimpleNamespace(before=read(filled), after=read(copy.file), file=copy.file, folder=str(copy.folder))


@pytest.mark.parametrize("table", ALIVE)
def test_nothing_of_this_kind_is_alive_afterwards(prepared, table):
    before, after = (next(iter(rows[table].values()), None) for rows in (prepared.before, prepared.after))
    for column, (alive, expected) in ALIVE[table].items():
        assert before[column] == (f"{alive}.000000" if alive is NOW else alive)
        assert after is None if expected is GONE else (
            after[column] is not None if expected is SET else after[column] == expected), column


def test_repositories_and_paths_point_to_the_rehearsal_and_other_values_stay(prepared):
    after, folder = prepared.after, prepared.folder
    assert [(row["repo_owner"], row["repo_name"], row["repo_path"], row["enabled"])
            for row in after["team_github_scopes"].values()] == [
        ("throw", "away", folder, 0), ("throw", "away-scope-2", folder, 0)]
    for table in ("agent_team_slots", "mail_team_members"):
        row, old = after[table][1], prepared.before[table][1]
        assert (row["repo_path"], row["repo_name"]) == (folder, "checkout") and row["repo_id"] != old["repo_id"]
    for table in ("github_check_run_history", "github_commit_status_history"):
        assert list(after[table]) == ["throw/away"]
    assert after["github_merge_attempts"][1]["repository"] == "throw/away"
    assert after["github_accepted_source_imports"][1]["accepted_repository"] == "throw/away"
    assert after["github_work_items"][1]["issue_url"] == "https://github.com/throw/away/issues/12"
    assert [row["path"] for row in after["projects"].values()] == [f"{folder}/project-1", f"{folder}/project-2"]
    assert [row["path"] for row in after["github_workspaces"].values()] == [f"{folder}/workspace-1", f"{folder}/workspace-2"]
    for name in ("charter", "bootstrap_prompt", "launch_options"):
        assert after["agent_team_slots"][1][name] is None

    named = {(rule.table, column) for rule in script.RULES for column in rule.sets or ()}
    assert {table for table in script.TABLES if not after[table]} == set("""signin_attempts maintainer_messages backups
        supervisor_report_grants agent_pane_bindings bridge_session_attachments session_cache usage_cache mcp_server_cache
        github_repository_names github_issue_links github_milestone_waits campaign_backlog_readings github_team_progress
        dependency_display_decisions github_work_progress_snapshots github_owner_followups campaign_design_reviews
        campaign_design_findings github_required_check_watches github_required_check_recipients
        github_revision_reviews host_monitoring_exceptions host_monitoring_gap_teams host_monitoring_gaps
        host_monitoring_holds host_monitoring_levels host_monitoring_mail_count_watermarks
        host_monitoring_readings host_monitoring_policy""".split())
    for table in script.TABLES:
        for old, new in zip(prepared.before[table].values(), after[table].values()):
            assert {k: v for k, v in old.items() if (table, k) not in named} == {
                k: v for k, v in new.items() if (table, k) not in named}, table
        assert len(after[table]) in (0, len(prepared.before[table])), table
    assert after["mail_messages"][1]["body_markdown"] == OLD_TEXT  # history


STATES = {
    ("conversation_messages", "state"): {
        "delivering": "may_not_have_arrived", "queued": "failed", "delivered": "delivered"},
    ("conversation_parts", "state"): {"waiting": "failed", "sent": "sent"},
    ("conversation_confirmations", "state"): {
        "sending": "cancelled", "reserved": "cancelled", "confirmed": "cancelled", "claimed": "claimed"},
    ("github_work_items", "dispatch_status"): {"pending": "cancelled", "escalated": "cancelled", "merged": "merged"},
    ("github_attempt_scope_revisions", "status"): {"proposed": "cancelled", "completed": "completed"},
    ("github_owner_observation_pauses", "status"): {"waiting": "ended"}, ("campaign_pace_requests", "status"): {"open": "closed"},
    ("github_revision_reviews", "status"): {"active": "superseded"},
    ("mail_messages", "request_status"): {"answered": "answered"},
    ("user_sessions", "revoked_at"): {"2026-01-01 00:00:00.000000": "2026-01-01 00:00:00.000000"},
}


@pytest.mark.parametrize("table, column, state, expected", [
    (*place, *states) for place, moves in STATES.items() for states in moves.items()])
def test_every_open_state_ends_and_an_ended_row_keeps_its_end(copy, table, column, state, expected):
    change(copy.file, "UPDATE github_required_check_watches SET completion_kind = 'passed'")  # a review can outlive it
    change(copy.file, f"UPDATE {table} SET {column} = ?", state)
    assert copy.run("--apply")[0] == 0
    assert read(copy.file)[table][1][column] == expected


async def code(db):
    with suppress(SigninError):
        return await local_signin.redeem_local_code(db, "A" * 32, "browser", False, None)


async def actor(db):
    with suppress(ExternalAgentMailAuthError):
        return await external_agent_mail_service.authenticate_actor(db, SECRET, local=True)


async def maintainer(db):
    with suppress(factory_maintainer.UserPolicyError):
        return await factory_maintainer.authenticate_maintainer(db, SECRET)


async def agent(db):
    row = await db.get(MailAgentSession, 1)
    if row.closed_at is not None:
        with pytest.raises(HTTPException, match="session_token_closed"):
            require_current_mail_session(row)
    return await _session_for_capability(db, SECRET)


async def link_code(db):
    links._attempts.clear()
    return await links.redeem_code(
        db, channel="slack", account_key="T1", chat_key="D2", sender_key="U1", sender_alt_key=None,
        external_message_id="m2", sent_at=NOW, text=CODE, content_kind="text", entry_method="typed", forwarded=False,
        edited=False, now=NOW)


CREDENTIALS = {
    "session": lambda db: resolve_session_identity(db, SECRET, NOW),
    "sign-in-code": code, "outside-actor": actor, "maintainer": maintainer, "agent": agent, "link-code": link_code,
    "supervisor-report": lambda db: db.scalar(report_authority("r", HASH, 1)),
    "lease": lambda db: github_workspace_service.get_leased_workspace(db, 1),
    "chat": lambda db: intake._link_of_sender(db, SimpleNamespace(
        channel="slack", account_key="T1", chat_key="D1", sender_key="U1", sender_alt_key=None)),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("use", CREDENTIALS.values(), ids=CREDENTIALS)
async def test_the_application_refuses_each_copied_credential(filled, prepared, tmp_path, use):
    for source, works in ((filled, True), (prepared.file, False)):
        engine = create_async_engine(f"sqlite+aiosqlite:///{shutil.copy(source, tmp_path / f'{works}.db')}")
        async with AsyncSession(engine) as db:
            assert (await use(db) is not None) is works
        await engine.dispose()


def test_a_dry_run_reports_the_same_and_a_second_run_finds_nothing(copy):
    before = dump(copy.file)
    code, dry = copy.run()
    assert code == 0 and "DRY RUN" in dry and dump(copy.file) == before
    code, done = copy.run("--apply")
    assert code == 0 and "DONE" in done and dump(copy.file) != before
    assert dry.splitlines()[:-1] == done.splitlines()[:-1] and len(done.splitlines()) > 40
    before = dump(copy.file)
    code, again = copy.run("--apply")
    assert code == 0 and again.splitlines()[:-1] == ["Nothing to change."] and dump(copy.file) == before


@pytest.mark.parametrize("statement, left", [
    ("UPDATE marketplaces SET url = 'https://github.com/Acme/App.git'", "marketplaces.url"),
    ("""UPDATE github_work_items SET delivery_policy = '{"run": "cd /srv/old/app && make"}'""",
     "github_work_items.delivery_policy"),
    ("CREATE TRIGGER back AFTER UPDATE ON user_sessions BEGIN UPDATE user_sessions SET revoked_at = NULL; END",
     "user_sessions.revoked_at"),
    ("CREATE TRIGGER back AFTER DELETE ON signin_attempts BEGIN INSERT INTO signin_attempts "
     "SELECT OLD.id, OLD.handle_sha256, 'local', NULL, 1, OLD.created_at, OLD.expires_at, NULL, NULL, 0; END",
     "signin_attempts"),
    ("CREATE TRIGGER back AFTER UPDATE ON conversation_messages BEGIN UPDATE conversation_messages SET state = 'waiting'; "
     "END", "conversation_messages.state"),
])
def test_a_leftover_is_named_and_everything_is_rolled_back(copy, statement, left):
    change(copy.file, statement)
    before = dump(copy.file)
    code, output = copy.run("--apply")
    assert code == 1 and f"left: {left}\n" in output and "DONE" not in output
    assert dump(copy.file) == before


# Every column that can be the only one that knows an old repository or an old path.
SOURCES = {
    "source": "team_github_scopes.repo_name github_issue_closures.repo_name campaign_design_reviews.repo_name",
    "other/source": """github_issue_links.repository github_milestone_waits.repository github_repository_names.name
        github_check_run_history.repository github_commit_status_history.repository github_merge_attempts.repository
        github_accepted_source_imports.accepted_repository""",
    "https://github.com/other/source/issues/7": """github_work_items.issue_url agent_team_presets.parent_issue_url
        campaign_design_findings.followup_issue_url""",
    "/elsewhere": """team_github_scopes.repo_path agent_team_slots.repo_path agent_team_slots.workspace_trust_target
        mail_team_members.repo_path agent_team_launch_items.repo_path github_workspaces.path projects.path
        mail_agent_sessions.cwd supervisor_sessions.checkout_path backups.file_path usage_cache.project_path
        session_cache.project_folder bridge_session_attachments.storage_path bridge_session_attachments.agent_path""",
    '{"checkout": "/elsewhere"}': "managed_supervisor_runs.specification",
    '[{"repository": "other/source"}]': "github_issue_links.blockers campaign_backlog_readings.target",
}


@pytest.mark.parametrize("source, value", [(source, value) for value, names in SOURCES.items() for source in names.split()])
def test_an_old_value_that_only_one_column_knows_is_found_elsewhere(copy, source, value):
    table, column = source.split(".")
    change(copy.file, f"UPDATE {table} SET {column} = ? WHERE rowid = 1", value)
    change(copy.file, "UPDATE marketplaces SET url = 'file:///elsewhere/x other/source.git acme/source'")
    before = dump(copy.file)
    code, output = copy.run("--apply")
    assert code == 1 and "left: marketplaces.url\n" in output and dump(copy.file) == before


def test_the_output_never_shows_a_value(copy):
    outputs = [copy.run(**options)[1] for options in (
        {"database": copy.file.with_name("none.db")}, {"root": "relative"}, {"repository": "no-owner"})]
    assert all(output.startswith("REFUSED:") for output in outputs)
    outputs += [copy.run()[1], copy.run("--apply")[1]]
    for word in (SECRET, HASH, CODE, "acme", OLD_PATH, "throw", "opaque", str(copy.file.parent.parent), "relative"):
        assert word not in "".join(outputs).lower().replace("ended:", ""), word


def alias(kind):
    return lambda copy: [other := copy.file.with_name("alias.db"), getattr(other, kind)(copy.configured)][0]


def other_schema(statement):
    return lambda copy: change(copy.file, statement)


@pytest.mark.parametrize("prepare, reason", [
    (lambda copy: copy.configured, "configured"),
    (lambda copy: os.path.relpath(copy.configured), "configured"),
    (alias("symlink_to"), "configured"), (alias("hardlink_to"), "configured"),
    (other_schema("CREATE TABLE conversation_connectors (id INTEGER)"), "conversation_connectors"),
    (other_schema("CREATE TABLE other_record (name VARCHAR PRIMARY KEY, applied_at DATETIME NOT NULL)"), "other_record"),
    (lambda copy: change(change(copy.file, "DROP TABLE deck_compat_migrations"),
                         "CREATE TABLE deck_compat_migrations (name TEXT, applied_at TEXT)"), "deck_compat_migrations"),
    (other_schema("CREATE TABLE sqliteXnotes (body TEXT)"), "sqliteXnotes"),
    (other_schema("ALTER TABLE projects ADD COLUMN token TEXT"), "projects"),
    (other_schema("ALTER TABLE projects ADD COLUMN shown TEXT AS (name) VIRTUAL"), "projects"),
    (other_schema("ALTER TABLE deck_compat_migrations ADD COLUMN shown TEXT AS (name) VIRTUAL"), "deck_compat_migrations"),
    (other_schema("DROP TABLE conversation_parts"), "conversation_parts"),
    (lambda copy: copy.file.with_name("none.db"), "not found"),
], ids=["same", "relative", "symlink", "hardlink", "new-table", "like-the-ledger", "other-ledger", "like-internal", "new-column", "generated-column", "generated-in-ledger", "old-schema", "missing"])
def test_a_wrong_file_is_refused_and_not_changed(copy, prepare, reason):
    database = prepare(copy)
    before = dump(copy.file), dump(copy.configured)
    code, output = copy.run("--apply", database=database)
    assert code == 2 and output.startswith("REFUSED:") and reason in output
    assert (dump(copy.file), dump(copy.configured)) == before


def test_a_database_that_something_uses_is_refused(copy):
    before = dump(copy.file)
    with closing(sqlite3.connect(copy.file)) as controller:
        controller.execute("SELECT count(*) FROM projects").fetchone()
        code, output = copy.run("--apply")
        assert code == 2 and "opened alone" in output
    with reference_phase_lock(f"sqlite+aiosqlite:///{copy.file}"):
        code, output = copy.run("--apply")
        assert code == 2 and "start" in output
    assert dump(copy.file) == before


@pytest.mark.parametrize("options", [(), ("--apply",)], ids=["dry-run", "apply"])
def test_both_locks_are_held_until_the_check_has_ended(copy, monkeypatch, options):
    tried, check = [], script._leftovers

    def check_while_others_try(*arguments):
        with pytest.raises(RuntimeError):
            with reference_phase_lock(f"sqlite+aiosqlite:///{copy.file}"):
                pass
        with closing(sqlite3.connect(copy.file, timeout=0)) as other, pytest.raises(sqlite3.OperationalError):
            other.execute("SELECT count(*) FROM projects")
        tried.append(True)
        return check(*arguments)

    monkeypatch.setattr(script, "_leftovers", check_while_others_try)
    assert copy.run(*options)[0] == 0 and tried == [True]


@pytest.mark.parametrize("name, reason", [("factory/configured.db", "configured"), ("third.db", "another file")])
def test_a_file_that_is_replaced_before_it_is_opened_is_refused(copy, monkeypatch, tmp_path, name, reason):
    """After the first look, another database takes the name of the copy."""
    connect, other = sqlite3.connect, tmp_path / name
    if not other.exists():
        shutil.copy(copy.configured, other)
    before = dump(other)

    def replace_then_connect(*arguments, **options):
        monkeypatch.setattr(script.sqlite3, "connect", connect)
        copy.file.unlink()
        copy.file.hardlink_to(other)
        return connect(*arguments, **options)

    monkeypatch.setattr(script.sqlite3, "connect", replace_then_connect)
    code, output = copy.run("--apply")
    assert code == 2 and reason in output
    assert dump(other) == before


def test_the_script_knows_every_table_and_column_of_the_application():
    models = {name: script._digest(table.columns.keys()) for name, table in Base.metadata.tables.items()}
    changed = sorted(name for name in models.keys() | script.TABLES if models.get(name) != script.TABLES.get(name))
    assert not changed, (
        f"Decide for each new table and column of {changed} whether the rehearsal must end, delete or rewrite it. "
        f"Then list it in {SCRIPT.name}: { {name: models.get(name) for name in changed} }")


def test_a_database_that_was_upgraded_from_v461_can_be_prepared(copy, tmp_path):
    upgraded = build_v461_starts(tmp_path / "v461").upgraded_again
    code, output = copy.run("--apply", database=upgraded)
    assert code == 0, output
    after = read(upgraded)
    assert {row["dispatch_status"] for row in after["github_work_items"].values()} <= {"merged", "completed", "cancelled"}
    assert {(row["repo_owner"], row["repo_path"]) for row in after["team_github_scopes"].values()} == {
        ("throw", str(copy.folder))}
