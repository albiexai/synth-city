"""`synth-city upgrade-check` against a database that the real v4.6.1 source made. No test reads a host process."""
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile

import pytest
from sqlalchemy.engine import make_url

from app.cli import upgrade_check as cli
from app.services.installation import upgrade_check as check
from app.upgrade_bootstrap import prepare_database_url
from tests.upgrade.v461_fixture import BACKEND, V461_SOURCE_SHA

T = "2026-12-24 12:00:00"
SIGN_IN = {
    "GITHUB_OAUTH_CLIENT_ID": "fake-client-id", "GITHUB_OAUTH_CLIENT_SECRET": "fake-client-secret",
    "OPERATOR_TOKEN": "fake-operator-key", "SYNTH_CITY_PUBLIC_URL": "https://fake-address.example",
}
TEAM = ("agent_team_presets", dict(id=1, name="Alpha", created_at=T, updated_at=T, autonomy_enabled=0))
SCOPE = ("team_github_scopes", dict(
    id=1, preset_id=1, repo_owner="o", repo_name="r", repo_path="/r", dispatch_label="a", design_label="b",
    merge_policy="human", max_approval_rounds=3, max_concurrent_dispatched=3, max_verification_retries=2,
    max_auto_merges_per_day=5, base_ref="x", builds_out_of_tree=0, max_build_parallelism=4, github_auth_mode="unknown",
    continuation_enabled=0, max_continuation_revisions=6, max_continuation_failed_heads=8,
    max_failed_heads_per_revision=2, max_scope_paths=32, max_scope_commands=16, enabled=0, created_at=T, updated_at=T))
ITEM = ("github_work_items", dict(
    id=1, scope_id=1, issue_number=77, issue_title="t", issue_url="u", github_updated_at=T, issue_type="code",
    dispatch_status="escalated", approval_round_count=0, retry_count=0, active_scope_revision=0,
    attempt_phase="implementation", diagnostic_retry_count=0, created_at=T, updated_at=T))
PANE = ("agent_pane_bindings", dict(id=1, pane_pid=4242, pane_proc_start="77", preset_id=1, created_at=T))
USER = ("factory_users", dict(id=5, github_login="octo", display_name="Octo", role="member", created_at=T))
ACTOR = ("mail_external_actors", dict(id=9, actor_key="tool", display_name="Tool", kind="external_tool", token_hash="h",
                                      created_at=T))
SUPERVISOR = ("supervisor_sessions", dict(id=3, actor_id=9, owner_user_id=5, preset_id=1, scope_id=1, provider="p",
                                          state="running", launch_mode="plain", created_at=T))
MEMBER = ("mail_team_members", dict(id=6, identity_key="k", repo_id="r", repo_path="/r", repo_name="r",
                                    display_name="Loner", participant_kind="repo", created_at=T, updated_at=T))
FLYING = (ITEM[0], ITEM[1] | {"dispatch_status": "dispatched"})
WORKSPACE = ("github_workspaces", dict(id=1, scope_id=1, path="/w", kind="worktree", dispatchable=1, enabled=1,
                                       leased_item_id=1, created_at=T, updated_at=T))
REVISION = ("github_attempt_scope_revisions", dict(
    id=1, work_item_id=1, dispatch_nonce="n", revision=1, owner_slot_id=1, owner_member_id=6, phase="implementation",
    execution_target="workspace", summary="s", allowed_paths="[]", allowed_actions="[]", allowed_commands="[]",
    prohibited_actions="[]", tool_fallbacks="{}", baseline_head_sha="a", baseline_tree_sha="b",
    originating_escalation_reason="r", expected_workspace_id=1, expected_lease_token_hash="h", max_failed_heads=2,
    failed_head_count=0, status="escalated", delivery_attempt_count=0, created_at=T))
APPROVAL = ("github_approval_requests", dict(
    id=1, work_item_id=1, request_kind="initial_plan", dispatch_nonce="n", approval_round=1, owner_member_id=6,
    leader_member_id=6, request_fingerprint="f", status="pending", created_at=T))
SESSION = ("mail_agent_sessions", dict(id=1, member_id=6, provider="p", source="s", session_key="k", wake_enabled=0,
                                       mailbox_status="connected", last_seen_at=T, created_at=T))


def row(base, **changes):
    return base[0], base[1] | changes


@pytest.fixture(scope="module")
def v461_schema(tmp_path_factory):
    root = tmp_path_factory.mktemp("v461-schema")
    archive = subprocess.check_output(["git", "archive", V461_SOURCE_SHA, "backend/app", "backend/mcp_shim"],
                                      cwd=BACKEND.parent)
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        bundle.extractall(root, filter="data")
    # Closing the engine moves the tables from the -wal file into the database.
    start = "import asyncio, app.database as d; asyncio.run(d.init_db()); asyncio.run(d.engine.dispose())"
    subprocess.run([sys.executable, "-B", "-c", start],
                   cwd=root, env={"HOME": str(root), "PATH": "", "PYTHONPATH": str(root / "backend")},
                   check=True, capture_output=True, timeout=120)
    assert not (root / "synth_city.db-wal").exists()
    return (root / "synth_city.db").read_bytes()


@pytest.fixture
def factory(v461_schema, tmp_path, monkeypatch, capsys):
    """run(*rows, env=.env values, args=more arguments) returns the exit code, the report and the printed text."""
    for name in check.V46Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setattr(check, "read_proc_stat", lambda pid: (1, "77") if pid == 4242 else None)
    monkeypatch.setattr(check, "process_is_confirmed_dead", lambda pid: pid not in (4242, 666))
    database, env_file = tmp_path / "synth_city.db", tmp_path / ".env"
    database.write_bytes(v461_schema)

    def run(*rows, env=None, args=()):
        with sqlite3.connect(database) as db:
            for table, values in rows:
                db.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                           tuple(values.values()))
        db.close()
        env_file.write_text("".join(f"{name}={value}\n" for name, value in (env or {}).items()))
        given = ["--database", str(database), "--env-file", str(env_file), *args]
        code = cli.main([*given, "--json"])
        report = json.loads(capsys.readouterr().out)
        assert cli.main(given) == code
        return code, report, capsys.readouterr().out

    run.database, run.env_file = database, env_file
    return run


def codes(report, part):
    return [entry["code"] for entry in report[part]]


def test_a_clean_factory_is_ready_and_the_other_check_is_named(factory):
    code, report, text = factory()
    assert (code, report["in_the_way"], report["told"], report["unknown"]) == (0, [], [], [])
    assert report["v46_sign_in"] == "off"
    assert "synth-city dependencies before-upgrade" in text and "READY" in text


BLOCKERS = [
    ("work_items", [TEAM, SCOPE, FLYING], "o/r#77 (dispatched)"),
    ("work_items", [FLYING], "None/None#77 (dispatched)"),  # its repository is gone
    ("new_work", [row(TEAM, autonomy_enabled=1), row(SCOPE, enabled=1)], "team 1 (Alpha): o/r"),
    # No Mail session exists for this agent.
    ("team_agents", [TEAM, PANE], "team 1 (Alpha), process 4242"),
    ("team_agents", [row(PANE, preset_id=None)], "deleted team, process 4242"),
    ("supervisors", [TEAM, SCOPE, USER, ACTOR, SUPERVISOR], "session 3, team 1 (running)"),
]


@pytest.mark.parametrize("name, rows, item", BLOCKERS)
def test_each_row_is_in_the_way_only_without_sign_in(factory, name, rows, item):
    code, report, text = factory(*rows)
    assert (code, codes(report, "in_the_way"), report["need_not_stop"]) == (1, [name], [])
    assert report["in_the_way"][0]["items"] == [item] and item in text
    code, report, _ = factory(env=SIGN_IN)
    assert (code, report["in_the_way"], codes(report, "need_not_stop")) == (0, [], [name])


@pytest.mark.parametrize("rows", [
    *([TEAM, SCOPE, row(ITEM, dispatch_status=state)]
      for state in ("merged", "completed", "closed", "cancelled", "withdrawn")),
    [row(TEAM, autonomy_enabled=1), SCOPE],
    [TEAM, row(SCOPE, enabled=1)],
    [TEAM, row(PANE, pane_pid=4243)],
    [TEAM, row(PANE, pane_proc_start="76")],  # the number now belongs to another process
    [TEAM, SCOPE, USER, ACTOR, row(SUPERVISOR, state="stopped", ended_at=T)],
    [TEAM, SCOPE, USER, ACTOR, row(SUPERVISOR, state="lost", ended_at=T)],
])
def test_finished_or_switched_off_is_not_in_the_way(factory, rows):
    code, report, _ = factory(*rows)
    assert (code, report["in_the_way"]) == (0, [])


def stopped(**changes):
    return row(ITEM, **changes)


@pytest.mark.parametrize("rows, says", [
    ([stopped()], 'You can still use "Retry" on its page.'),
    ([stopped(attention_disposition='{"kind": "waiting"}')], 'You can still use "Retry" on its page.'),
    ([stopped(attention_disposition='{"kind": "split"}')], "Its page offers no retry."),
    ([stopped(pr_number=5)], "Its page offers no retry."),
    ([stopped(), APPROVAL], "Its page offers no retry."),
    ([stopped(active_scope_revision=1, dispatch_nonce="n"), row(REVISION, status="completed")],
     "Its page offers no retry."),
    ([stopped(dispatch_status="failed")], "It retries after a later update of its issue."),
    ([stopped(dispatch_status="failed", pr_number=5)], "It does not retry by itself."),
    ([stopped(retry_requested_at=T)], "A requested retry may run when the team resumes, if the item is still eligible."),
])
def test_a_stopped_item_that_holds_nothing_need_not_stop(factory, rows, says):
    """#3193: it blocks nothing, and the line promises no retry that v4.6 refuses."""
    code, report, text = factory(TEAM, SCOPE, *rows)
    assert (code, report["in_the_way"], codes(report, "need_not_stop")) == (0, [], ["stopped_items"])
    [line] = report["need_not_stop"][0]["items"]
    assert line.startswith("o/r#77 (") and line.endswith(says) and line in text


@pytest.mark.parametrize("rows, holds, action", [
    ([stopped(), WORKSPACE], "holds a workspace.", 'Use "Force-release workspace" on its page.'),
    ([stopped(active_scope_revision=1, dispatch_nonce="n"), REVISION], "holds an unended scope revision.",
     "Ask the Leader to end it."),
    ([stopped(dispatch_status="failed", active_scope_revision=1, dispatch_nonce="n"), WORKSPACE, REVISION],
     "holds a workspace and an unended scope revision.",
     'Ask the Leader to end the revision, and use "Force-release workspace" on its page.'),
])
def test_a_stopped_item_that_holds_something_is_in_the_way(factory, rows, holds, action):
    code, report, _ = factory(TEAM, SCOPE, *rows)
    assert (code, codes(report, "in_the_way"), report["need_not_stop"]) == (1, ["held_stopped_items"], [])
    [line] = report["in_the_way"][0]["items"]
    assert holds in line and line.endswith(action)
    code, report, _ = factory(env=SIGN_IN)
    assert (code, report["in_the_way"], codes(report, "need_not_stop")) == (0, [], ["held_stopped_items"])


@pytest.mark.parametrize("rows, held", [
    ([], []),
    ([row(REVISION, status="completed")], []),  # the revision of an earlier attempt
    ([WORKSPACE], ["held_stopped_items"]),
])
def test_a_stopped_item_whose_current_revision_cannot_be_found_is_2(factory, rows, held):
    """#3193: what the check cannot read beats what it can, and the advice for what is held stays."""
    item = stopped(active_scope_revision=1, dispatch_nonce="now")
    code, report, _ = factory(TEAM, SCOPE, item, *rows)
    assert (code, codes(report, "in_the_way"), codes(report, "need_not_stop")) == (2, held, [])
    assert report["unknown"] == ["o/r#77 (escalated): scope revision 1 is not found"]
    code, report, _ = factory(env=SIGN_IN)
    assert (code, codes(report, "in_the_way"), codes(report, "need_not_stop")) == (2, [], held)


def test_the_advice_for_work_in_flight_names_the_action_of_the_page(factory):
    _, report, _ = factory(TEAM, SCOPE, FLYING)
    assert '"Abandon work item"' in report["in_the_way"][0]["summary"]
    assert "counts as stopped" in report["in_the_way"][0]["summary"]


def test_the_start_of_the_new_version_leaves_stopped_items_as_they_were(factory):
    factory(TEAM, SCOPE, stopped(), stopped(id=2, issue_number=78, dispatch_status="failed"))
    read = "SELECT id, dispatch_status, retry_count, retry_requested_at, dispatch_nonce FROM github_work_items"
    with sqlite3.connect(factory.database) as db:
        before = db.execute(read).fetchall()
    db.close()
    home = factory.database.parent
    start = "import asyncio, app.database as d; asyncio.run(d.init_db()); asyncio.run(d.engine.dispose())"
    subprocess.run([sys.executable, "-B", "-c", start], cwd=home, check=True, capture_output=True, timeout=120,
                   env={"HOME": str(home), "PATH": "", "PYTHONPATH": str(BACKEND),
                        "DATABASE_URL": f"sqlite+aiosqlite:///{factory.database}"})
    with sqlite3.connect(factory.database) as db:
        assert db.execute(read).fetchall() == before and len(before) == 2
    db.close()


@pytest.mark.parametrize("value", ["false", "0", "no"])
def test_mail_tokens_off_means_sign_in_was_off(factory, value):
    code, report, _ = factory(TEAM, PANE, USER, env=SIGN_IN | {"MAIL_CAPABILITY_TOKENS_REQUIRED": value})
    assert (code, report["v46_sign_in"]) == (1, "off")
    assert codes(report, "told") == ["mail_tokens", "github_turns_on", "unchecked_accounts"]
    assert "MAIL_CAPABILITY_TOKENS_REQUIRED" in report["told"][1]["summary"]
    assert report["told"][1]["items"] == ["user 5 (octo)"]


def test_the_environment_beats_the_env_file(factory, monkeypatch):
    monkeypatch.setenv("mail_capability_tokens_required", "false")
    code, report, _ = factory(TEAM, PANE, env=SIGN_IN | {"MAIL_CAPABILITY_TOKENS_REQUIRED": "true"})
    assert (code, report["v46_sign_in"]) == (1, "off")
    assert report["from_environment"] == ["MAIL_CAPABILITY_TOKENS_REQUIRED"]


@pytest.mark.parametrize("rows, env, told", [
    ([MEMBER, SESSION], {}, {"agents_outside_teams": ["member 6 (Loner), r"]}),
    ([MEMBER, row(SESSION, closed_at=T)], {}, {}),
    ([MEMBER, row(SESSION, pid=4243)], {}, {}),
    ([ACTOR], {}, {"external_actors": ["actor 9 (Tool)"]}),
    ([ACTOR, row(TEAM, supervisor_actor_id=9)], {}, {}),
    ([row(ACTOR, revoked_at=T)], {}, {}),
    ([row(ACTOR, actor_key="deck-ui-1234")], {}, {}),
    ([row(USER, github_user_id=12)], {}, {}),
    ([USER], {}, {"unchecked_accounts": ["user 5 (octo)"]}),
    ([], {"SYNTH_CITY_PUBLIC_URL": "https://fake-address.example"}, {
        "github_stays_off": ["GITHUB_OAUTH_CLIENT_ID", "GITHUB_OAUTH_CLIENT_SECRET"], "public_address": []}),
    ([], {"SYNTH_CITY_PUBLIC_URL": "http://fake-address.example"}, {"github_stays_off": [
        "GITHUB_OAUTH_CLIENT_ID", "GITHUB_OAUTH_CLIENT_SECRET", "SYNTH_CITY_PUBLIC_URL"], "public_address": []}),
    ([], SIGN_IN | {"SYNTH_CITY_PUBLIC_URL": "http://fake-address.example"}, {
        "github_stays_off": ["SYNTH_CITY_PUBLIC_URL"], "public_address": []}),
    ([row(USER, github_user_id=12)], SIGN_IN | {"OPERATOR_TOKEN": ""}, {"github_turns_on": ["user 5 (octo)"]}),
    ([], SIGN_IN, {}),
])
def test_what_is_told_does_not_block(factory, rows, env, told):
    code, report, _ = factory(*rows, env=env)
    assert (code, {entry["code"]: entry["items"] for entry in report["told"]}) == (0, told)


def test_another_platform_is_told(factory, monkeypatch):
    monkeypatch.setattr(check.sys, "platform", "darwin")
    code, report, _ = factory()
    assert (code, codes(report, "told")) == (0, ["platform"])


@pytest.mark.parametrize("env", [{}, SIGN_IN])
def test_a_process_that_cannot_be_read_beats_every_other_result(factory, env):
    code, report, text = factory(TEAM, SCOPE, ITEM, row(PANE, pane_pid=666), env=env)
    assert (code, report["unknown"]) == (2, ["team 1 (Alpha), process 666"])
    assert "COULD NOT TELL" in text and "READY" not in text


def test_what_cannot_be_read_is_2_and_no_value_is_printed(factory, tmp_path, capsys, monkeypatch):
    secret = "fake-private-value"
    code, report, text = factory(env={"MAIL_CAPABILITY_TOKENS_REQUIRED": secret})
    assert code == 2 and "MAIL_CAPABILITY_TOKENS_REQUIRED" in report["error"] and secret not in str(report) + text
    for args in (["--env-file", str(tmp_path / "absent")], ["--env-file", str(tmp_path)],
                 ["--database", str(tmp_path / "absent.db")], ["--database", str(factory.env_file)]):
        assert factory(args=args)[0] == 2, args
    assert not (tmp_path / "absent.db").exists()
    opened = []
    with monkeypatch.context() as patch:
        patch.setattr("aiosqlite.connect", lambda *args, **kwargs: opened.append(args))
        assert (factory(args=["--database", str(tmp_path / "absent.db")])[0], opened) == (2, [])
    named = f"sqlite+aiosqlite:///file:{factory.database}?uri=true&x={secret}"  # opening it would add files
    for address in (secret, f"sqlite+aiosqlite:///./{secret}/a.db", named):
        factory.env_file.write_text(f"DATABASE_URL={address}\n")
        assert cli.main(["--env-file", str(factory.env_file)]) == 2
        printed = capsys.readouterr()
        assert secret not in printed.out + printed.err and (address == secret or "--database" in printed.out)
    assert not list(tmp_path.glob("*-shm"))
    assert cli.main(["--scope", secret]) == 3
    assert secret not in capsys.readouterr().err


def test_setting_values_and_control_characters_never_reach_the_output(factory):
    _, report, text = factory(row(TEAM, name="A\x1b[2Jb\n", autonomy_enabled=1), row(SCOPE, enabled=1), USER,
                              env=SIGN_IN | {"MAIL_CAPABILITY_TOKENS_REQUIRED": "0"})
    assert not [value for value in SIGN_IN.values() if value in text or value in json.dumps(report)]
    assert report["in_the_way"][0]["items"] == ["team 1 (A?[2Jb?): o/r"] and "\x1b" not in text


def test_the_exit_code_survives_an_output_that_cannot_show_it(factory, monkeypatch):
    factory(row(TEAM, name="Team \N{ROCKET}", autonomy_enabled=1), row(SCOPE, enabled=1))
    args = ["--database", str(factory.database), "--env-file", str(factory.env_file)]
    ascii_only = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    monkeypatch.setattr(sys, "stdout", ascii_only)
    assert cli.main(args) == 1
    assert b"team 1 (Team \\U0001f680): o/r" in ascii_only.buffer.getvalue()
    process = subprocess.Popen([sys.executable, "-c", "import sys; from app.cli.upgrade_check import main;"
                                "sys.stdin.read(); sys.exit(main(sys.argv[1:]))", *args], cwd=BACKEND, text=True,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    process.stdout.close()
    process.stdin.close()
    assert (process.stderr.read(), process.wait(timeout=60)) == ("", 2)  # nobody saw the answer
    process.stderr.close()
    monkeypatch.setattr(sys, "stdout", None)
    assert cli.main(args) == 2


@pytest.mark.parametrize("change, more, code", [
    ("SELECT 1", "", 0),
    ("UPDATE agent_team_presets SET autonomy_enabled = 1", "", 1),
    ("DROP TABLE factory_users", "", 2),  # the last query fails, after the others have worked
    ("SELECT 1", "--env-file /absent", 2),
    ("SELECT 1", "--database /absent", 2),
    ("SELECT 1", "--unknown", 3),
    ("SELECT 1", ">&-", 2),
    ("UPDATE agent_team_presets SET autonomy_enabled = 1", ">&-", 2),
])
def test_every_exit_code_of_a_real_process(factory, change, more, code):
    factory(TEAM, row(SCOPE, enabled=1))
    with sqlite3.connect(factory.database) as db:
        db.execute(change)
    db.close()
    command = f'exec "$0" -m app.cli.upgrade_check --database "$1" --env-file "$2" {more}'
    result = subprocess.run(["sh", "-c", command, sys.executable, factory.database, factory.env_file], cwd=BACKEND,
                            text=True, capture_output=True, timeout=60)
    assert result.returncode == code, result.stderr
    assert (result.stderr == "") == (code != 3) and "Traceback" not in result.stderr


def test_a_running_controllers_newest_rows_are_read(factory):
    writer = sqlite3.connect(factory.database)
    writer.execute("PRAGMA wal_autocheckpoint=0")
    try:
        for table, values in (TEAM, SCOPE, FLYING):
            writer.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                           tuple(values.values()))
        writer.commit()
        before = factory.database.read_bytes()
        factory.env_file.write_text("")
        assert cli.main(["--database", str(factory.database), "--env-file", str(factory.env_file)]) == 1
        assert factory.database.read_bytes() == before
        # Only a plain address surely names the file that v4.6 has open. The old name holds a clean copy.
        factory.database.with_name("claude_registry.db").write_bytes(before)
        factory.database.with_name("link.db").symlink_to("claude_registry.db")
        # SQLAlchemy shortens "folder/.." as text, so v4.6 does not follow this link. A clean copy waits behind it.
        (factory.database.parent / "far/in").mkdir(parents=True)
        for name in ("synth_city.db", "link.db"):
            (factory.database.parent / "far" / name).write_bytes(before)
        factory.database.with_name("folder").symlink_to("far/in")
        files = set(factory.database.parent.iterdir())
        for name, code in {"synth_city.db": 1, "synth_city.db?immutable=1": 2, "synth_city.db?uri=true&cache=shared": 2,
                           "synth_city.db?mode=memory": 2, "synth_city.db?timeout=9": 2, "claude_registry.db": 2,
                           "link.db": 2, "folder/../link.db": 2, "folder/../synth_city.db": 1}.items():
            factory.env_file.write_text(f"DATABASE_URL=sqlite+aiosqlite:///./{name}\n")
            result = cli.main(["--env-file", str(factory.env_file)])
            assert (result, set(factory.database.parent.iterdir())) == (code, files), name
        # The folder of the settings file is a real folder for v4.6, also when --env-file names it through a link.
        (factory.database.parent / "far/in/.env").write_text("DATABASE_URL=sqlite+aiosqlite:///../synth_city.db\n")
        assert cli.main(["--env-file", str(factory.database.with_name("folder") / ".env")]) == 0
        # A copy that lost its -shm file: reading it would add a file, so the answer is "could not tell".
        copy = factory.database.with_name("copy.db")
        copy.write_bytes(before)
        Path(f"{copy}-wal").write_bytes(Path(f"{factory.database}-wal").read_bytes())
        assert cli.main(["--database", str(copy), "--env-file", str(factory.env_file)]) == 2
        assert not Path(f"{copy}-shm").exists()
    finally:
        writer.close()


@pytest.mark.parametrize("address", ["./folder/../factory.db", "~/claude_registry.db", "./~/claude_registry.db"])
def test_a_database_that_v46_moved_is_not_judged_by_a_file_beside_it(
        factory, v461_schema, monkeypatch, capsys, address):
    run = factory.database.parent
    factory(TEAM, SCOPE, FLYING)
    factory.database.rename(run / "claude_registry.db")
    (run / "factory.db").write_bytes(v461_schema)
    (run / "far/in").mkdir(parents=True)
    (run / "~").mkdir()
    for link, target in {"folder": "far/in", "far/factory.db": "../claude_registry.db",
                         "~/claude_registry.db": "../factory.db"}.items():
        (run / link).symlink_to(target)
    monkeypatch.setenv("HOME", str(run))
    url = f"sqlite+aiosqlite:///{address}"
    factory.env_file.write_text(f"DATABASE_URL={url}\n")
    for _start in ("first", "again"):
        # The controller's own code moves the file on its first start, and finds it by its record later.
        opened = prepare_database_url(url, explicit=True, cwd=run, home=run)
        assert make_url(opened).database == str(factory.database)
        before = {path: path.is_file() and path.read_bytes() for path in run.rglob("*")}
        assert cli.main(["--env-file", str(factory.env_file)]) == 2
        assert "Give the file with --database." in capsys.readouterr().out
        assert cli.main(["--env-file", str(factory.env_file), "--database", str(factory.database)]) == 1
        assert {path: path.is_file() and path.read_bytes() for path in run.rglob("*")} == before


def test_the_command_changes_nothing_and_never_loads_the_controllers_database(v461_schema, tmp_path):
    home, service, caller, install = (tmp_path / name for name in ("home", "service", "caller", "install"))
    for folder in (home, service, caller, install / "scripts", install / "backend/venv/bin"):
        folder.mkdir(parents=True)
    shutil.copy(BACKEND.parent / "scripts/synth-city", install / "scripts")
    (install / "backend/app").symlink_to(BACKEND / "app")
    python = install / "backend/venv/bin/python"
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python.chmod(0o755)
    (service / "synth_city.db").write_bytes(v461_schema)
    (service / "settings").write_text("DATABASE_URL=sqlite+aiosqlite:///./synth_city.db\n")
    (caller / ".env").write_text("MAIL_CAPABILITY_TOKENS_REQUIRED=broken\n")
    (caller / "json.py").write_text("raise SystemExit(9)\n")

    def files():
        return {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}

    before = files()
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"}
    args = ["--env-file", "../service/settings", "--json"]
    result = subprocess.run([str(install / "scripts/synth-city"), "upgrade-check", *args], cwd=caller, env=env,
                            text=True, capture_output=True, timeout=60)
    assert (result.returncode, json.loads(result.stdout)["in_the_way"]) == (0, []), result.stderr
    probe = ("import sys; from app.cli.upgrade_check import main; code = main(sys.argv[1:]);"
             "print([name for name in ('app.database', 'app.config') if name in sys.modules]); sys.exit(code)")
    result = subprocess.run([sys.executable, "-P", "-c", probe, *args], cwd=caller,
                            env=env | {"PYTHONPATH": str(BACKEND)}, text=True, capture_output=True, timeout=60)
    assert (result.returncode, result.stdout.splitlines()[-1]) == (0, "[]"), result.stderr
    assert files() == before
