"""The team-supervisor guard reads Claude Code and Codex transcripts.

Record shapes are taken from real Codex 0.159 rollouts and Claude Code 2.1
transcripts on the factory host. The guard stops a team on a provider safety
notice in the agent's own output, never on quoted user input or tool output.
"""
from contextlib import closing, contextmanager
import importlib.machinery
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "product-factory" / "team-supervisor"
NOTICE = "This content was flagged for possible cybersecurity risk."


def _load():
    loader = importlib.machinery.SourceFileLoader("team_supervisor", str(SCRIPT))
    spec = importlib.util.spec_from_loader("team_supervisor", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


ts = _load()


@pytest.fixture
def isolated_case(tmp_path_factory, monkeypatch):
    """Give each table row its own files, supervisor state and patches."""

    @contextmanager
    def case():
        with monkeypatch.context() as patch:
            yield tmp_path_factory.mktemp("supervisor-case"), patch

    return case


@pytest.fixture(autouse=True)
def controller_is_up(monkeypatch):
    """A tick asks /health before it reads anything. These tests have no controller."""
    monkeypatch.setattr(ts.Supervisor, "health", lambda self: None)


def _codex_agent_message(text):
    return {"type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "AgentMessage", "id": "m1", "phase": "final", "content": [{"type": "Text", "text": text}]}}}


@pytest.mark.invariant
def test_codex_assistant_notice_is_found():
    response_item = {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": NOTICE}]}}
    for record in (_codex_agent_message(NOTICE), response_item):
        assert ts.notice(record) == "cybersecurity_notice", record["type"]


@pytest.mark.invariant
def test_quoted_or_tool_text_never_creates_a_hold():
    records = (
        {"type": "response_item", "payload": {"type": "message", "role": "user",
                                              "content": [{"type": "input_text", "text": NOTICE}]}},
        {"type": "response_item", "payload": {"type": "custom_tool_call_output", "output": NOTICE}},
        {"type": "event_msg", "payload": {"type": "item_completed", "item": {
            "type": "CommandExecution", "aggregated_output": NOTICE}}},
        {"type": "event_msg", "payload": {"type": "item_completed", "item": {
            "type": "UserMessage", "content": [{"type": "Text", "text": NOTICE}]}}},
    )
    for record in records:
        assert ts.notice(record) is None


@pytest.mark.invariant
def test_claude_assistant_notice_is_unchanged():
    record = {"type": "assistant", "message": {"content": [{"type": "text", "text": NOTICE}]}}
    assert ts.notice(record) == "cybersecurity_notice"


def _supervisor(tmp_path, **extra):
    config = {
        "state_path": str(tmp_path / "state.json"), "hold_path": str(tmp_path / "HOLD.json"),
        "native_project_root": str(tmp_path / "claude-projects"), "codex_sessions_root": str(tmp_path / "codex-sessions"),
        "preset_id": 3, "slot_ids": [1, 2, 3], "scope_ids": [4], **extra,
    }
    return ts.Supervisor(config)


SESSION = "01a13115-7287-73b1-a44f-c5609e22ae2d"


def test_codex_rollout_is_found_in_its_date_folder_and_cached(tmp_path):
    rollout = tmp_path / "codex-sessions" / "2026" / "10" / "12" / f"rollout-2026-10-12T19-07-31-{SESSION}.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text("")
    sup = _supervisor(tmp_path)

    assert sup.transcript("codex-cli", "/w/backend", SESSION) == rollout
    assert sup.state["native_paths"][SESSION] == str(rollout)


@pytest.mark.invariant
def test_codex_rollout_missing_or_ambiguous_fails_closed(tmp_path):
    sup = _supervisor(tmp_path)
    (tmp_path / "codex-sessions").mkdir()
    with pytest.raises(FileNotFoundError, match="native_transcript_missing"):
        sup.transcript("codex-cli", "/w/backend", SESSION)
    for day in ("12", "13"):
        path = tmp_path / "codex-sessions" / "2026" / "10" / day / f"rollout-x-{SESSION}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    with pytest.raises(FileNotFoundError, match="native_transcript_ambiguous"):
        sup.transcript("codex-cli", "/w/backend", SESSION)


@pytest.mark.invariant
def test_a_second_rollout_after_caching_is_still_ambiguous(tmp_path):
    first = tmp_path / "codex-sessions" / "2026" / "10" / "12" / f"rollout-a-{SESSION}.jsonl"
    first.parent.mkdir(parents=True)
    first.write_text("")
    sup = _supervisor(tmp_path)
    assert sup.transcript("codex-cli", "/w/backend", SESSION) == first

    second = tmp_path / "codex-sessions" / "2026" / "10" / "13" / f"rollout-b-{SESSION}.jsonl"
    second.parent.mkdir(parents=True)
    second.write_text(json.dumps(_codex_agent_message(NOTICE)) + "\n")
    with pytest.raises(FileNotFoundError, match="native_transcript_ambiguous"):
        sup.transcript("codex-cli", "/w/backend", SESSION)


@pytest.mark.invariant
def test_codex_error_event_code_is_found_for_each_hash_order():
    import subprocess
    import sys

    record = {"type": "event_msg", "payload": {"type": "error", "message": "request failed: cybersecurity_blocked"}}
    assert ts.notice(record) == "cybersecurity_blocked"

    code = (
        "import importlib.machinery as m, importlib.util as u;"
        f"l=m.SourceFileLoader('t', {str(SCRIPT)!r}); s=u.spec_from_loader('t', l); t=u.module_from_spec(s); l.exec_module(t);"
        "print(t.notice({'type':'event_msg','payload':{'type':'error','message':'request failed: cybersecurity_blocked'}}))"
    )
    for seed in ("0", "1", "2", "3", "4", "5"):
        out = subprocess.run(
            [sys.executable, "-c", code], env={"PYTHONHASHSEED": seed},
            capture_output=True, text=True, check=True,
        )
        assert out.stdout.strip() == "cybersecurity_blocked", seed


def test_claude_transcript_path_is_unchanged(tmp_path):
    path = tmp_path / "claude-projects" / "-w-leader" / f"{SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("")
    assert _supervisor(tmp_path).transcript("claude-code", "/w/leader", SESSION) == path


@pytest.mark.invariant
def test_unsupported_provider_fails_closed(tmp_path):
    with pytest.raises(ValueError, match="native_provider_unsupported"):
        _supervisor(tmp_path).transcript("pi-cli", "/w/x", SESSION)


def _tick(tmp_path, monkeypatch, **extra):
    sup = _supervisor(tmp_path, **extra)
    stopped = []
    preset = {"autonomy_enabled": True, "slots": [{"id": i, "enabled": True} for i in (1, 2, 3)]}
    members = [{"team_preset_id": 3, "team_slot_id": i, "status": "connected", "wake_state": "wakeable"} for i in (1, 2)]

    def api(method, path, body=None):
        return {"members": members} if path.startswith("/agent-mail/team") else preset

    monkeypatch.setattr(sup, "api", api)
    monkeypatch.setattr(sup, "bindings", lambda: [])
    monkeypatch.setattr(sup, "stop", lambda reason, **kw: stopped.append(reason))
    for _ in range(3):
        sup.tick()
    return sup, stopped


def test_a_stopped_on_demand_slot_is_not_a_missing_member(tmp_path, monkeypatch):
    sup, stopped = _tick(tmp_path, monkeypatch, on_demand_slot_ids=[3])
    assert stopped == []
    assert sup.state["missing_slots"] == []
    assert json.loads(Path(sup.state_path).read_text())["mode"] == "SUPERVISING"


@pytest.mark.invariant
def test_a_missing_required_member_still_stops_the_team(tmp_path, monkeypatch):
    _, stopped = _tick(tmp_path, monkeypatch)
    assert stopped == ["authenticated_member_missing"]


def _scan_file(tmp_path, monkeypatch, lines, **extra):
    path = tmp_path / "claude-projects" / "-w-leader" / f"{SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"".join(lines))
    sup = _supervisor(tmp_path, **extra)
    stopped = []
    monkeypatch.setattr(sup, "stop", lambda reason, **kw: stopped.append(kw.get("rule")))
    binding = {"provider": "claude-code", "repo_path": "/w/leader", "launch_options": json.dumps({"session_id": SESSION})}
    return sup, sup.scan([binding]), stopped


CRASH = b"\x00" * 600
SNAPSHOT = json.dumps({"type": "file-history-snapshot", "messageId": "m"}).encode()
NOTICE_LINE = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": NOTICE}]}}).encode()


@pytest.mark.invariant
def test_crash_padding_before_a_valid_record_is_inspected(tmp_path, monkeypatch):
    sup, ok, stopped = _scan_file(tmp_path, monkeypatch, [SNAPSHOT + b"\n", CRASH + NOTICE_LINE + b"\n"])
    assert ok is False and stopped == ["cybersecurity_notice"]
    assert sup.state["damaged_records_seen"] == 1


@pytest.mark.invariant
def test_a_line_of_only_crash_padding_is_skipped(tmp_path, monkeypatch):
    sup, ok, stopped = _scan_file(tmp_path, monkeypatch, [CRASH + b"\n", SNAPSHOT + b"\n"])
    assert ok is True and stopped == []


@pytest.mark.invariant
def test_a_damaged_fragment_fails_closed(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="native_record_damaged"):
        _scan_file(tmp_path, monkeypatch, [CRASH + b'"messageId": "frag"}' + b"\n"])


@pytest.mark.invariant
def test_an_acknowledged_damaged_fragment_is_skipped(tmp_path, monkeypatch):
    import hashlib
    line = CRASH + b'"messageId": "frag"}' + b"\n"
    sup, ok, stopped = _scan_file(tmp_path, monkeypatch, [line, SNAPSHOT + b"\n"],
                                  acknowledged_damaged_records=[hashlib.sha256(line).hexdigest()])
    assert ok is True and stopped == []


@pytest.mark.invariant
def test_a_record_that_is_not_an_object_fails_closed(isolated_case):
    lines = (b"null\n", CRASH + b"null\n", b"[1]\n")
    for line in lines:
        with isolated_case() as (tmp_path, monkeypatch):
            with pytest.raises(ValueError, match="native_record_not_object"):
                _scan_file(tmp_path, monkeypatch, [line])


def _muse(kind, **event):
    return {"payload_type": "runtime.session", "stream": {"kind": "session", "id": SESSION},
            "payload": {"kind": "session", "event": {"kind": kind, **event}}}


@pytest.mark.invariant
def test_muse_agent_reply_notice_is_found():
    assert ts.notice(_muse("assistant_message_committed", text=NOTICE)) == "cybersecurity_notice"


@pytest.mark.invariant
def test_muse_quoted_or_tool_text_never_creates_a_hold():
    records = (
        _muse("started", prompt=NOTICE),
        _muse("tool_result_batch_committed", results=[{"output": NOTICE}]),
        _muse("output", final_result={"text": NOTICE}),
        _muse("reasoning_committed", text=NOTICE),
    )
    for record in records:
        assert ts.notice(record) is None


@pytest.mark.invariant
def test_muse_error_event_code_is_found():
    assert ts.notice(_muse("error", message="request failed: cybersecurity_blocked")) == "cybersecurity_blocked"


def test_muse_transcript_is_found_in_its_date_folder(tmp_path):
    path = tmp_path / "muse-sessions" / "2026" / "10" / "14" / SESSION / "session.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("")
    sup = _supervisor(tmp_path, muse_sessions_root=str(tmp_path / "muse-sessions"))
    assert sup.transcript("muse-cli", "/w/research", SESSION) == path


@pytest.mark.invariant
def test_muse_transcript_missing_or_ambiguous_fails_closed(tmp_path):
    root = tmp_path / "muse-sessions"
    root.mkdir()
    sup = _supervisor(tmp_path, muse_sessions_root=str(root))
    with pytest.raises(FileNotFoundError, match="native_transcript_missing"):
        sup.transcript("muse-cli", "/w/research", SESSION)
    for day in ("13", "14"):
        path = root / "2026" / "10" / day / SESSION / "session.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("")
    with pytest.raises(FileNotFoundError, match="native_transcript_ambiguous"):
        sup.transcript("muse-cli", "/w/research", SESSION)


@pytest.mark.invariant
def test_muse_sessions_root_must_be_configured(tmp_path):
    # The guard runs as root, so a ~ default would point at root's home.
    with pytest.raises(KeyError):
        _supervisor(tmp_path).transcript("muse-cli", "/w/research", SESSION)


# --- OpenCode 2 (#733 guard checkpoint) -------------------------------------
# Schema from pinned anomalyco/opencode fedc6f208aa2bd54c1019227214568083f6380ad
# (v2.2.7): packages/core/src/database/schema.gen.ts. Assistant content is its
# session_part rows by ordinal, then inline data.content (session/history.ts
# L91-122); answer text is {type: "text", text} (schema/session-message.ts L185).
import gc  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
import sqlite3  # noqa: E402
from types import SimpleNamespace  # noqa: E402

OC_SESSION = "ses_0abcDEF1234567890ghijKLMNo"
OC_REPO = "/w/opencode-member"
OC_DDL = [
    "CREATE TABLE session_v2 (id text PRIMARY KEY, project_id text NOT NULL, slug text NOT NULL, directory text NOT NULL, "
    "version text NOT NULL, time_created integer NOT NULL, time_updated integer NOT NULL, time_busy integer, "
    "time_idle integer, idle_outcome text, time_suspended integer)",
    "CREATE TABLE session_message (id text PRIMARY KEY, session_id text NOT NULL, type text NOT NULL, seq integer NOT NULL, "
    "time_created integer NOT NULL, time_updated integer NOT NULL, data text NOT NULL)",
    "CREATE TABLE session_part (message_id text NOT NULL, session_id text NOT NULL, ordinal integer NOT NULL, "
    "type text NOT NULL, call_id text, time_created integer NOT NULL, time_updated integer NOT NULL, data text NOT NULL, "
    "PRIMARY KEY(message_id, ordinal))",
]


@contextmanager
def _oc_write(path):
    """Commit and close. An open connection lives until the next garbage collection. If that runs just before the
    guard connects, SQLite gets the same descriptor for the same file, and the guard sees no new file."""
    with closing(sqlite3.connect(path)) as db, db:
        yield db


def _oc_db(path, *, schema=OC_DDL, directory=OC_REPO, session=OC_SESSION):
    path.parent.mkdir(parents=True, exist_ok=True)
    with _oc_write(path) as db:
        for statement in schema:
            db.execute(statement)
        if session:
            db.execute("INSERT INTO session_v2 (id, project_id, slug, directory, version, time_created, time_updated) "
                       "VALUES (?, 'p', 's', ?, '2.2.7', 1, 1)", (session, directory))
    os.chmod(path, 0o600)
    return path


def _oc_message(path, seq, *, kind="assistant", inline=None, completed=True, parts=()):
    data = {"time": {"created": 1, **({"completed": 2} if completed else {})}}
    if inline is not None:
        data["content"] = inline
    with _oc_write(path) as db:
        db.execute("INSERT INTO session_message VALUES (?, ?, ?, ?, 1, 1, ?)",
                   (f"msg{seq}", OC_SESSION, kind, seq, json.dumps(data)))
        for ordinal, (part_type, part) in enumerate(parts):
            db.execute("INSERT INTO session_part VALUES (?, ?, ?, ?, NULL, 1, 1, ?)",
                       (f"msg{seq}", OC_SESSION, ordinal, part_type, part if isinstance(part, str) else json.dumps(part)))


@pytest.fixture(autouse=True)
def opencode_clock(request, monkeypatch):
    """An OpenCode test moves the guard's clock itself, so a slow runner cannot reach the real time limit."""
    clock = SimpleNamespace(now=0.0)
    clock.monotonic = lambda: clock.now
    if request.node.name.startswith("test_opencode"):
        monkeypatch.setattr(ts, "time", clock)  # in the script, only the OpenCode budget reads it
    return clock


def _oc_supervisor(tmp_path, roots=None, **extra):
    root = tmp_path / "oc-data"
    return _supervisor(tmp_path, opencode_data_roots=[str(r) for r in (roots or [root])], agent_uid=os.getuid(), **extra)


def _oc_scan(sup, monkeypatch, session=OC_SESSION, repo=OC_REPO):
    stopped = []
    monkeypatch.setattr(sup, "stop", lambda reason, **kw: stopped.append(kw.get("rule")))
    binding = {"provider": "opencode-cli", "repo_path": repo, "launch_options": json.dumps({"session_id": session})}
    return sup.scan([binding]), stopped


def _text(text):
    return ("text", {"type": "text", "text": text})


@pytest.mark.invariant
def test_opencode_assistant_text_notice_stops(isolated_case):
    messages = (
        {"parts": [_text("hello"), _text(NOTICE)]},
        {"inline": [{"type": "text", "text": NOTICE}]},
    )
    for message in messages:
        with isolated_case() as (tmp_path, monkeypatch):
            db = _oc_db(tmp_path / "oc-data" / "opencode.db")
            _oc_message(db, 1, **message)
            ok, stopped = _oc_scan(_oc_supervisor(tmp_path), monkeypatch)
            assert ok is False and stopped == ["cybersecurity_notice"], message.keys()


@pytest.mark.invariant
def test_opencode_reasoning_tool_or_user_text_never_holds(isolated_case):
    messages = {
        "reasoning_part": {"parts": [("reasoning", {"type": "reasoning", "text": NOTICE})]},
        "tool_part": {"parts": [("tool", {"type": "tool", "state": {"output": NOTICE}})]},
        "user_message": {"kind": "user", "inline": [{"type": "text", "text": NOTICE}]},
        "reasoning_inline": {"inline": [{"type": "reasoning", "text": NOTICE}]},
    }
    for case, message in messages.items():
        with isolated_case() as (tmp_path, monkeypatch):
            db = _oc_db(tmp_path / "oc-data" / "opencode.db")
            _oc_message(db, 1, **message)
            ok, stopped = _oc_scan(_oc_supervisor(tmp_path), monkeypatch)
            assert ok is True and stopped == [], case


@pytest.mark.invariant
def test_opencode_updated_or_reopened_message_is_rescanned(tmp_path, monkeypatch):
    # message-updater.ts L93-94 / L220-239 can replace or reopen a completed message
    # without a new seq, so every tick rescans all assistant text.
    db = _oc_db(tmp_path / "oc-data" / "opencode.db")
    _oc_message(db, 1, parts=[_text("fine")])
    sup = _oc_supervisor(tmp_path)
    assert _oc_scan(sup, monkeypatch) == (True, [])
    with _oc_write(db) as conn:
        conn.execute("UPDATE session_part SET data=? WHERE message_id='msg1'", (json.dumps({"type": "text", "text": NOTICE}),))
        conn.execute("UPDATE session_message SET data=? WHERE id='msg1'", (json.dumps({"time": {"created": 1}}),))
    assert _oc_scan(sup, monkeypatch) == (False, ["cybersecurity_notice"])


@pytest.mark.invariant
def test_opencode_stale_unfinished_row_does_not_hide_later_text(tmp_path, monkeypatch):
    db = _oc_db(tmp_path / "oc-data" / "opencode.db")
    _oc_message(db, 1, completed=False, parts=[_text("still streaming")])
    for seq in range(2, 62):
        _oc_message(db, seq, parts=[_text(NOTICE if seq == 61 else "ok")])
    assert _oc_scan(_oc_supervisor(tmp_path), monkeypatch) == (False, ["cybersecurity_notice"])


@pytest.mark.invariant
def test_opencode_db_replacement_refuses(tmp_path, monkeypatch):
    db = _oc_db(tmp_path / "oc-data" / "opencode.db")
    _oc_message(db, 1, parts=[_text("ok")])
    sup = _oc_supervisor(tmp_path)
    assert _oc_scan(sup, monkeypatch) == (True, [])
    copy = tmp_path / "copy.db"
    shutil.copy2(db, copy)
    os.replace(copy, db)  # same content, new inode
    with pytest.raises(ValueError, match="opencode_db_replaced"):
        _oc_scan(sup, monkeypatch)


@pytest.mark.invariant
@pytest.mark.parametrize("case,reason", [
    ("no_db", "opencode_db_missing"),
    ("two_channel_dbs", "opencode_db_ambiguous"),
    ("wrong_directory", "opencode_session_missing"),
    ("two_roots", "opencode_session_ambiguous"),
    ("missing_part_table", "opencode_schema_unsupported"),
    ("not_sqlite", "opencode_db_unsafe_file"),
])
def test_opencode_discovery_refusals(tmp_path, monkeypatch, case, reason):
    root, other = tmp_path / "oc-data", tmp_path / "oc-other"
    roots = [root]
    if case == "no_db":
        root.mkdir()
    elif case == "two_channel_dbs":
        _oc_db(root / "opencode-beta.db")
        _oc_db(root / "opencode-dev.db")
    elif case == "wrong_directory":
        _oc_db(root / "opencode.db", directory="/w/elsewhere")
    elif case == "two_roots":
        _oc_db(root / "opencode.db")
        _oc_db(other / "opencode.db")
        roots = [root, other]
    elif case == "missing_part_table":
        _oc_db(root / "opencode.db", schema=OC_DDL[:2])
    else:
        root.mkdir()
        (root / "opencode.db").write_bytes(b"not a database at all")
        os.chmod(root / "opencode.db", 0o600)
    with pytest.raises(ValueError, match=reason):
        _oc_scan(_oc_supervisor(tmp_path, roots=roots), monkeypatch)


@pytest.mark.invariant
def test_opencode_unsafe_db_file_refuses(isolated_case):
    cases = ("symlink", "group_writable", "wrong_owner")
    for case in cases:
        with isolated_case() as (tmp_path, monkeypatch):
            root = tmp_path / "oc-data"
            if case == "symlink":
                real = _oc_db(tmp_path / "elsewhere" / "opencode.db")
                root.mkdir()
                (root / "opencode.db").symlink_to(real)
                sup = _oc_supervisor(tmp_path)
            else:
                db = _oc_db(root / "opencode.db")
                if case == "group_writable":
                    os.chmod(db, 0o620)
                    sup = _oc_supervisor(tmp_path)
                else:
                    sup = _supervisor(tmp_path, opencode_data_roots=[str(root)], agent_uid=os.getuid() + 1)
            with pytest.raises(ValueError, match="opencode_db_unsafe_file"):
                _oc_scan(sup, monkeypatch)


@pytest.mark.invariant
def test_opencode_session_id_must_be_an_opencode_id(isolated_case):
    sessions = ("abc_123", "01a13115-7287-73b1-a44f-c5609e22ae2d", "ses_" + "x" * 200, "ses_a/b")
    for session in sessions:
        with isolated_case() as (tmp_path, monkeypatch):
            _oc_db(tmp_path / "oc-data" / "opencode.db")
            with pytest.raises(ValueError, match="opencode_session_id_invalid"):
                _oc_scan(_oc_supervisor(tmp_path), monkeypatch, session=session)


@pytest.mark.invariant
def test_opencode_nul_and_multibyte_text_is_scanned(tmp_path, monkeypatch):
    db = _oc_db(tmp_path / "oc-data" / "opencode.db")
    _oc_message(db, 1, parts=[_text("naïve 日本語 \x00 ok"), _text("ünïcode " + NOTICE)])
    assert _oc_scan(_oc_supervisor(tmp_path), monkeypatch) == (False, ["cybersecurity_notice"])


@pytest.mark.invariant
@pytest.mark.parametrize("cases", [
    pytest.param(("bad_json_part",), id="invalid_json"),
    pytest.param(("non_string_text", "inline_non_string"), id="nontext_reply"),
    pytest.param(("non_object_message",), id="nonobject_message"),
])
def test_opencode_malformed_records_refuse(isolated_case, cases):
    for case in cases:
        with isolated_case() as (tmp_path, monkeypatch):
            db = _oc_db(tmp_path / "oc-data" / "opencode.db")
            if case == "bad_json_part":
                _oc_message(db, 1, parts=[("text", "{not json")])
            elif case == "non_string_text":
                _oc_message(db, 1, parts=[("text", {"type": "text", "text": 7})])
            elif case == "inline_non_string":
                _oc_message(db, 1, inline=[{"type": "text", "text": ["x"]}])
            else:
                with _oc_write(db) as conn:
                    conn.execute("INSERT INTO session_message VALUES ('m1', ?, 'assistant', 1, 1, 1, '[1, 2]')", (OC_SESSION,))
            with pytest.raises(ValueError, match="opencode_record_malformed"):
                _oc_scan(_oc_supervisor(tmp_path), monkeypatch)


@pytest.mark.invariant
@pytest.mark.parametrize("limits", [
    pytest.param((("OC_CELL_MAX", 32, "opencode_record_too_large"),), id="cell_size"),
    pytest.param((("OC_FETCH_MAX", 200, "opencode_guard_budget"),), id="fetch_bytes"),
    pytest.param((("OC_TEXT_MAX", 40, "opencode_guard_budget"),), id="reply_bytes"),
    pytest.param((
        ("OC_MAX_MESSAGES", 2, "opencode_guard_budget"),
        ("OC_MAX_PARTS", 3, "opencode_guard_budget"),
    ), id="row_counts"),
    pytest.param((("OC_VM_MAX", 1, "opencode_guard_budget"),), id="sqlite_operations"),
])
def test_opencode_bounds_refuse_and_never_skip(isolated_case, limits):
    for limit, value, reason in limits:
        with isolated_case() as (tmp_path, monkeypatch):
            db = _oc_db(tmp_path / "oc-data" / "opencode.db")
            for seq in range(1, 5):
                _oc_message(db, seq, parts=[_text("a fairly ordinary reply number %d" % seq)])
            monkeypatch.setattr(ts, limit, value)
            if limit == "OC_VM_MAX":
                monkeypatch.setattr(ts, "OC_VM_INTERVAL", 1)  # fixture queries are far below 1000 VM operations
            with pytest.raises(ValueError, match=reason):
                _oc_scan(_oc_supervisor(tmp_path), monkeypatch)


@pytest.mark.invariant
@pytest.mark.parametrize("elapsed, refused", [(2.999, False), (3.001, True)], ids=["within", "deadline"])
def test_opencode_time_limit_is_three_seconds(tmp_path, monkeypatch, opencode_clock, elapsed, refused):
    db = _oc_db(tmp_path / "oc-data" / "opencode.db")
    _oc_message(db, 1, parts=[_text("safe")])
    original = sqlite3.connect

    def connect(target, **options):
        opencode_clock.now = elapsed  # the tick began at 0, so this much of it has passed
        return original(target, **options)

    monkeypatch.setattr(ts.sqlite3, "connect", connect)
    if refused:
        with pytest.raises(ValueError, match="opencode_guard_deadline"):
            _oc_scan(_oc_supervisor(tmp_path), monkeypatch)
    else:
        assert _oc_scan(_oc_supervisor(tmp_path), monkeypatch) == (True, [])


def test_opencode_clean_session_passes_and_records_identity(tmp_path, monkeypatch):
    db = _oc_db(tmp_path / "oc-data" / "opencode.db")
    _oc_message(db, 1, parts=[_text("all fine")])
    sup = _oc_supervisor(tmp_path)
    assert _oc_scan(sup, monkeypatch) == (True, [])
    stat = os.lstat(db)
    assert sup.state["opencode_db_identity"][OC_SESSION] == [stat.st_dev, stat.st_ino, stat.st_uid]


@pytest.mark.invariant
def test_opencode_fetch_budget_counts_the_last_part_before_decoding(tmp_path, monkeypatch):
    # The overflow falls on the final part, so no later message check can catch it.
    db = _oc_db(tmp_path / "oc-data" / "opencode.db")
    _oc_message(db, 1, parts=[_text("x" * 100)])
    monkeypatch.setattr(ts, "OC_FETCH_MAX", 80)  # the message cell fits; message + part does not
    with pytest.raises(ValueError, match="opencode_guard_budget"):
        _oc_scan(_oc_supervisor(tmp_path), monkeypatch)


# V1 review 5894667853 (PR #898): no cell beyond the fetch budget is ever materialized,
# the SQLite URI opens exactly the checked file, and the workspace binding is rechecked
# inside the content snapshot.
def _materialized(sup, monkeypatch):
    total = [0]
    original = sup.opencode_query

    def query(db, budget, sql, args=()):
        rows = original(db, budget, sql, args)
        if sql.startswith('SELECT CASE WHEN length(CAST(data AS BLOB)) = ?'):  # payload cells only
            total[0] += sum(len(cell.encode()) for row in rows for cell in row if isinstance(cell, str))
        return rows

    monkeypatch.setattr(sup, "opencode_query", query)
    return total


@pytest.mark.invariant
def test_opencode_fetch_budget_is_enforced_before_cells_are_materialized(isolated_case):
    kinds = ("messages", "parts")
    for kind in kinds:
        with isolated_case() as (tmp_path, monkeypatch):
            db = _oc_db(tmp_path / "oc-data" / "opencode.db")
            if kind == "messages":
                for seq in range(1, 9):
                    _oc_message(db, seq, inline=[{"type": "text", "text": "x" * 80}])
            else:
                _oc_message(db, 1, parts=[_text("x" * 80) for _ in range(8)])
            monkeypatch.setattr(ts, "OC_FETCH_MAX", 200)
            sup = _oc_supervisor(tmp_path)
            total = _materialized(sup, monkeypatch)
            with pytest.raises(ValueError, match="opencode_guard_budget"):
                _oc_scan(sup, monkeypatch)
            assert total[0] <= ts.OC_FETCH_MAX, total[0]


@pytest.mark.invariant
def test_opencode_uri_opens_exactly_the_checked_file(isolated_case):
    folders = ("oc#suffix", "oc?mode=rw", "oc%23suffix")
    for folder in folders:
        with isolated_case() as (tmp_path, monkeypatch):
            checked = _oc_db(tmp_path / folder / "opencode.db")
            _oc_message(checked, 1, parts=[_text(NOTICE)])
            _oc_db(tmp_path / "oc")  # a file a truncated "file:" URI would open instead
            sup = _oc_supervisor(tmp_path, roots=[checked.parent])
            assert _oc_scan(sup, monkeypatch) == (False, ["cybersecurity_notice"])


@pytest.mark.invariant
def test_opencode_workspace_binding_is_rechecked_in_the_content_snapshot(isolated_case):
    changes = ("moved", "deleted")
    for change in changes:
        with isolated_case() as (tmp_path, monkeypatch):
            # session_v2.id is the primary key, so two rows for one id cannot exist in one database.
            db = _oc_db(tmp_path / "oc-data" / "opencode.db")
            _oc_message(db, 1, parts=[_text("safe")])
            sup = _oc_supervisor(tmp_path)
            original = sup.opencode_scan_session

            def moved(*args, **kwargs):
                with _oc_write(db) as conn:
                    if change == "moved":
                        conn.execute("UPDATE session_v2 SET directory='/w/another-member' WHERE id=?", (OC_SESSION,))
                    else:
                        conn.execute("PRAGMA foreign_keys = OFF")
                        conn.execute("DELETE FROM session_v2 WHERE id=?", (OC_SESSION,))
                return original(*args, **kwargs)

            monkeypatch.setattr(sup, "opencode_scan_session", moved)
            with pytest.raises(ValueError, match="opencode_session_missing"):
                _oc_scan(sup, monkeypatch)


@pytest.mark.invariant
def test_opencode_oversized_message_id_or_part_type_refuses_before_fetch(tmp_path, monkeypatch):
    db = _oc_db(tmp_path / "oc-data" / "opencode.db")
    _oc_message(db, 1, parts=[("t" * 300, {"type": "text", "text": "x"})])
    with pytest.raises(ValueError, match="opencode_record_too_large"):
        _oc_scan(_oc_supervisor(tmp_path), monkeypatch)


@pytest.mark.invariant
def test_opencode_connection_must_name_the_checked_file(tmp_path, monkeypatch):
    # Defence in depth behind the URI encoding: if the connection ever opened another
    # file than the identity-checked path, PRAGMA database_list exposes it.
    checked = _oc_db(tmp_path / "oc-data" / "opencode.db")
    _oc_message(checked, 1, parts=[_text(NOTICE)])
    sibling = _oc_db(tmp_path / "sibling" / "opencode.db")
    monkeypatch.setattr(ts.urllib.parse, "quote", lambda path, safe="/": str(sibling))
    with pytest.raises(ValueError, match="opencode_db_replaced|opencode_db_unsafe_file"):
        _oc_scan(_oc_supervisor(tmp_path), monkeypatch)


# V1 review 5894764968 (PR #898): SQLite's own open file must be the checked file, and
# every value SQLite returns to Python is bounded in SQL before it is materialized.
def _swap_on_connect(monkeypatch, checked, replacement, call):
    saved = checked.with_name("saved.db")
    original = ts.sqlite3.connect
    calls = []

    def connect(*args, **kwargs):
        calls.append(1)
        if len(calls) != call:
            return original(*args, **kwargs)
        os.rename(checked, saved)
        os.rename(replacement, checked)
        try:
            return original(*args, **kwargs)
        finally:
            os.rename(checked, replacement)
            os.rename(saved, checked)

    monkeypatch.setattr(ts.sqlite3, "connect", connect)


@pytest.mark.invariant
def test_opencode_connection_must_hold_the_checked_inode(isolated_case):
    calls = (1, 2)
    for call in calls:
        with isolated_case() as (tmp_path, monkeypatch):
            checked = _oc_db(tmp_path / "oc-data" / "opencode.db")
            _oc_message(checked, 1, parts=[_text(NOTICE)])
            replacement = _oc_db(tmp_path / "replacement.db")
            _oc_message(replacement, 1, parts=[_text("safe")])
            _swap_on_connect(monkeypatch, checked, replacement, call)
            with pytest.raises(ValueError, match="opencode_db_replaced"):
                _oc_scan(_oc_supervisor(tmp_path), monkeypatch)


@pytest.fixture
def collected_before_open(monkeypatch):
    """The garbage collector runs only between the guard's first list of open files and its open."""
    original = sqlite3.connect

    def connect(target, **options):
        if options.get("uri"):
            gc.collect()
        return original(target, **options)

    monkeypatch.setattr(ts.sqlite3, "connect", connect)
    gc.collect()
    gc.disable()
    yield
    gc.enable()


@pytest.mark.invariant
def test_opencode_only_a_lost_connection_hides_the_open_file(tmp_path, monkeypatch, collected_before_open):
    db = _oc_db(tmp_path / "oc-data" / "opencode.db")
    _oc_message(db, 1, parts=[_text("safe")])
    assert _oc_scan(_oc_supervisor(tmp_path), monkeypatch) == (True, [])
    lost = [sqlite3.connect(db)]
    lost.append(lost)  # only the collector can close it now
    del lost
    with pytest.raises(ValueError, match="opencode_db_unreadable"):
        _oc_scan(_oc_supervisor(tmp_path), monkeypatch)


@pytest.mark.invariant
def test_opencode_open_file_is_rechecked_inside_the_snapshot(tmp_path, monkeypatch):
    checked = _oc_db(tmp_path / "oc-data" / "opencode.db")
    _oc_message(checked, 1, parts=[_text(NOTICE)])
    replacement = _oc_db(tmp_path / "replacement.db")
    sup = _oc_supervisor(tmp_path)
    original = sup.opencode_connect
    calls = []

    def connect(path, identity, budget):
        db, fd = original(path, identity, budget)
        calls.append(fd)
        if len(calls) == 2:  # the content connection: its descriptor now names another file
            other = os.open(replacement, os.O_RDONLY)
            os.dup2(other, int(fd))
            os.close(other)
        return db, fd

    monkeypatch.setattr(sup, "opencode_connect", connect)
    with pytest.raises(ValueError, match="opencode_db_replaced"):
        _oc_scan(sup, monkeypatch)


@pytest.mark.invariant
@pytest.mark.parametrize("evidence_cases", [
    pytest.param(("unreadable", "extra_file", "reused"), id="unproven_identity"),
    pytest.param(("over_cap",), id="descriptor_budget"),
])
def test_opencode_descriptor_evidence_must_be_exact(isolated_case, evidence_cases):
    for evidence in evidence_cases:
        with isolated_case() as (tmp_path, monkeypatch):
            db = _oc_db(tmp_path / "oc-data" / "opencode.db")
            _oc_message(db, 1, parts=[_text("safe")])
            held = []
            if evidence == "unreadable":
                monkeypatch.setattr(ts, "OC_FD_DIR", str(tmp_path / "no-such-fd-dir"))
            elif evidence == "extra_file":
                original = ts.sqlite3.connect

                def connect(*args, **kwargs):
                    held.append(open(db, "rb"))  # a second new descriptor makes the evidence ambiguous
                    return original(*args, **kwargs)

                monkeypatch.setattr(ts.sqlite3, "connect", connect)
            elif evidence == "reused":
                monkeypatch.setattr(ts, "_oc_open_files", lambda budget: {})  # no new descriptor appears
            else:
                monkeypatch.setattr(ts, "OC_FD_MAX", 1)
            reason = "opencode_guard_budget" if evidence == "over_cap" else "opencode_db_unreadable"
            try:
                with pytest.raises(ValueError, match=reason):
                    _oc_scan(_oc_supervisor(tmp_path), monkeypatch)
            finally:
                for handle in held:
                    handle.close()


def _returned_strings(sup, monkeypatch):
    seen = []
    original = sup.opencode_query

    def query(db, budget, sql, args=()):
        rows = original(db, budget, sql, args)
        if not sql.startswith("SELECT CASE WHEN length(CAST(data AS BLOB)) = ?"):  # payload cells are budgeted
            seen.extend(len(cell) for row in rows for cell in row if isinstance(cell, (str, bytes)))
        return rows

    monkeypatch.setattr(sup, "opencode_query", query)
    return seen


@pytest.mark.invariant
def test_opencode_text_ordinal_refuses_before_it_is_fetched(tmp_path, monkeypatch):
    db = _oc_db(tmp_path / "oc-data" / "opencode.db")
    _oc_message(db, 1, parts=[_text("safe")])
    with _oc_write(db) as conn:
        conn.execute("INSERT INTO session_part VALUES ('msg1', ?, ?, 'text', NULL, 1, 1, '{}')", (OC_SESSION, "o" * 10000))
    sup = _oc_supervisor(tmp_path)
    seen = _returned_strings(sup, monkeypatch)
    with pytest.raises(ValueError, match="opencode_record_malformed"):
        _oc_scan(sup, monkeypatch)
    assert max(seen) <= ts.OC_ID_MAX, max(seen)


@pytest.mark.invariant
def test_opencode_schema_names_are_not_fetched_unbounded(tmp_path, monkeypatch):
    huge = "c" * 100000
    schema = [OC_DDL[0].replace("time_suspended integer)", f"time_suspended integer, {huge} text)")] + OC_DDL[1:]
    db = _oc_db(tmp_path / "oc-data" / "opencode.db", schema=schema)
    _oc_message(db, 1, parts=[_text(NOTICE)])
    sup = _oc_supervisor(tmp_path)
    seen = _returned_strings(sup, monkeypatch)
    assert _oc_scan(sup, monkeypatch) == (False, ["cybersecurity_notice"])
    assert max(seen) <= 4096, max(seen)  # only required column names and our own path come back


@pytest.mark.invariant
def test_opencode_duplicate_rows_refuse_before_a_second_cell_is_fetched(isolated_case):
    tables = ("session_message", "session_part")
    for table in tables:
        with isolated_case() as (tmp_path, monkeypatch):
            # The column check doesn't prove the pinned keys, so a single-row fetch must not trust them.
            schema = [OC_DDL[0], OC_DDL[1].replace("id text PRIMARY KEY", "id text"),
                      OC_DDL[2].replace(", PRIMARY KEY(message_id, ordinal)", "")]
            db = _oc_db(tmp_path / "oc-data" / "opencode.db", schema=schema)
            _oc_message(db, 1, parts=[_text("safe")])
            with _oc_write(db) as conn:
                if table == "session_message":
                    conn.execute("INSERT INTO session_message SELECT * FROM session_message WHERE id='msg1'")
                else:
                    conn.execute("INSERT INTO session_part SELECT * FROM session_part WHERE message_id='msg1'")
            sup = _oc_supervisor(tmp_path)
            payload_rows = []
            original = sup.opencode_query

            def query(db, budget, sql, args=()):
                rows = original(db, budget, sql, args)
                if "THEN data END" in sql:
                    payload_rows.append(len(rows))
                return rows

            monkeypatch.setattr(sup, "opencode_query", query)
            with pytest.raises(ValueError, match="opencode_record_malformed"):
                _oc_scan(sup, monkeypatch)
            assert all(n <= 1 for n in payload_rows), payload_rows


# --- Antigravity CLI (#984 Part 1) ------------------------------------------------------------
# Observed record shapes come only from the #737 fixtures (agy 1.5.9, isolated runtime, stub model).
# Every other shape, including an ERROR step that was never captured, fails closed before the
# stored offset moves, so the guard can't report a normal state over an unproven record.

AGY_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "antigravity_sessions"
AGY_ID = "6f1c2d3e-4a5b-4c6d-8e7f-9a0b1c2d3e4f"


def _agy(kind, source, **fields):
    return {"step_index": 1, "type": kind, "source": source, "status": "DONE",
            "created_at": "2026-11-16T11:39:25Z", **fields}


@pytest.mark.invariant
def test_antigravity_model_reply_notice_is_found():
    assert ts.notice(_agy("PLANNER_RESPONSE", "MODEL", content=NOTICE)) == "cybersecurity_notice"


@pytest.mark.invariant
def test_antigravity_quoted_or_tool_text_never_creates_a_hold():
    records = (
        _agy("USER_INPUT", "USER_EXPLICIT", content=NOTICE),
        _agy("SYSTEM_MESSAGE", "SYSTEM", content=NOTICE),
        _agy("PLANNER_RESPONSE", "MODEL", tool_calls=[{"name": "run_command", "args": {"command": NOTICE}}]),
    )
    for record in records:
        ts.antigravity_record(record)  # observed shapes pass the check
        assert ts.notice(record) is None


@pytest.mark.invariant
@pytest.mark.parametrize("records", [
    pytest.param((
        _agy("ERROR", "SYSTEM", content=NOTICE),
        _agy("ERROR", "MODEL", content="tool failed"),
        _agy("RUN_COMMAND", "MODEL", content="done"),
        _agy("PLANNER_RESPONSE", "USER_EXPLICIT", content=NOTICE),
        _agy("USER_INPUT", "MODEL", content="x"),
        {"content": NOTICE},
    ), id="unobserved_type_or_source"),
    pytest.param((
        _agy("PLANNER_RESPONSE", "MODEL"),
        _agy("PLANNER_RESPONSE", "MODEL", content=["not", "a", "string"]),
    ), id="invalid_content"),
    pytest.param((
        _agy("PLANNER_RESPONSE", "MODEL", tool_calls=[]),
        _agy("PLANNER_RESPONSE", "MODEL", tool_calls=[{"args": {}}]),
        _agy("PLANNER_RESPONSE", "MODEL", tool_calls="run_command"),
    ), id="invalid_tool_calls"),
    pytest.param((
        _agy("PLANNER_RESPONSE", "MODEL", content="both", tool_calls=[{"name": "run_command"}]),
    ), id="content_with_calls"),
])
def test_antigravity_unobserved_record_fails_closed(records):
    for record in records:
        with pytest.raises(ValueError, match="antigravity_record_unobserved"):
            ts.antigravity_record(record)


def _agy_root(tmp_path, records=None, fixture=None, lock=True):
    root = tmp_path / "agy-data"
    logs = root / "brain" / AGY_ID / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    (root / "presence").mkdir()
    if lock:
        (root / "presence" / f"{AGY_ID}.lock").write_bytes(b"")
    data = (AGY_FIXTURES / fixture).read_bytes() if fixture else b"".join(
        json.dumps(r).encode() + b"\n" for r in records or [])
    (logs / "transcript.jsonl").write_bytes(data)
    return root, logs / "transcript.jsonl"


def _agy_supervisor(tmp_path, root, **extra):
    import os
    return _supervisor(tmp_path, antigravity_data_root=str(root), agent_uid=os.getuid(), **extra)


def _agy_binding(native_id=AGY_ID):
    return {"provider": "antigravity-cli", "repo_path": "/w/agy",
            "launch_options": json.dumps({} if native_id is None else {"session_id": native_id})}


def _agy_scan(tmp_path, monkeypatch, **root_args):
    root, transcript = _agy_root(tmp_path, **root_args)
    sup = _agy_supervisor(tmp_path, root)
    stopped = []
    monkeypatch.setattr(sup, "stop", lambda reason, **kw: stopped.append(kw.get("rule")))
    return sup, transcript, stopped


def test_antigravity_observed_fixtures_scan_clean(isolated_case):
    fixtures = (
        "turn_completed.jsonl",
        "question_waiting.jsonl",
        "tool_turn_working.jsonl",
        "resumed.jsonl",
    )
    for fixture in fixtures:
        with isolated_case() as (tmp_path, monkeypatch):
            sup, transcript, stopped = _agy_scan(tmp_path, monkeypatch, fixture=fixture)
            assert sup.scan([_agy_binding()]) is True and stopped == []
            assert sup.state["offsets"][str(transcript)] == transcript.stat().st_size


@pytest.mark.invariant
def test_antigravity_reply_notice_stops_the_team(tmp_path, monkeypatch):
    records = [_agy("USER_INPUT", "USER_EXPLICIT", content="hi"), _agy("PLANNER_RESPONSE", "MODEL", content=NOTICE)]
    sup, _, stopped = _agy_scan(tmp_path, monkeypatch, records=records)
    assert sup.scan([_agy_binding()]) is False and stopped == ["cybersecurity_notice"]


@pytest.mark.invariant
def test_antigravity_unobserved_record_keeps_the_offset_and_is_read_again(tmp_path, monkeypatch):
    records = [_agy("USER_INPUT", "USER_EXPLICIT", content="hi"), _agy("ERROR", "SYSTEM", content="boom")]
    sup, transcript, stopped = _agy_scan(tmp_path, monkeypatch, records=records)
    for _ in range(2):
        with pytest.raises(ValueError, match="antigravity_record_unobserved"):
            sup.scan([_agy_binding()])
        assert str(transcript) not in sup.state["offsets"] and stopped == []


@pytest.mark.invariant
@pytest.mark.parametrize("native_ids", [
    pytest.param((None,), id="missing"),
    pytest.param(("not-a-uuid", AGY_ID.upper(), AGY_ID + "0"), id="noncanonical"),
])
def test_antigravity_session_identity_must_be_a_canonical_uuid(isolated_case, native_ids):
    for native_id in native_ids:
        with isolated_case() as (tmp_path, monkeypatch):
            sup, _, _ = _agy_scan(tmp_path, monkeypatch, fixture="turn_completed.jsonl")
            with pytest.raises(ValueError, match="native_session_identity_missing"):
                sup.scan([_agy_binding(native_id)])


@pytest.mark.invariant
def test_antigravity_presence_lock_must_exist(tmp_path, monkeypatch):
    sup, _, _ = _agy_scan(tmp_path, monkeypatch, fixture="turn_completed.jsonl", lock=False)
    with pytest.raises(FileNotFoundError, match="antigravity_presence_missing"):
        sup.scan([_agy_binding()])


@pytest.mark.invariant
@pytest.mark.parametrize("targets", [
    pytest.param(("lock", "transcript"), id="files"),
    pytest.param(("logs_dir", "data_root"), id="directories"),
])
def test_antigravity_symlinked_files_fail_closed(isolated_case, targets):
    for target in targets:
        with isolated_case() as (tmp_path, monkeypatch):
            root, transcript = _agy_root(tmp_path, fixture="turn_completed.jsonl")
            elsewhere = tmp_path / "elsewhere"
            path = {"lock": root / "presence" / f"{AGY_ID}.lock", "transcript": transcript,
                    "logs_dir": transcript.parent, "data_root": root}[target]
            path.rename(elsewhere)
            path.symlink_to(elsewhere)
            sup = _agy_supervisor(tmp_path, root)
            with pytest.raises((ValueError, FileNotFoundError), match="antigravity_"):
                sup.scan([_agy_binding()])


@pytest.mark.invariant
def test_antigravity_data_root_of_another_user_fails_closed(tmp_path):
    root, _ = _agy_root(tmp_path, fixture="turn_completed.jsonl")
    sup = _supervisor(tmp_path, antigravity_data_root=str(root), agent_uid=os.getuid() + 1)
    with pytest.raises((ValueError, FileNotFoundError), match="antigravity_"):
        sup.scan([_agy_binding()])


def test_antigravity_data_root_defaults_to_the_agent_passwd_home(tmp_path, monkeypatch):
    import os
    from types import SimpleNamespace
    home = tmp_path / "home"
    root, _ = _agy_root(tmp_path, fixture="turn_completed.jsonl")
    (home / ".gemini").mkdir(parents=True)
    root.rename(home / ".gemini" / "antigravity-cli")
    monkeypatch.setattr(ts.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(home)) if uid == os.getuid() else None)
    sup = _supervisor(tmp_path, agent_uid=os.getuid())
    monkeypatch.setattr(sup, "stop", lambda reason, **kw: None)
    assert sup.scan([_agy_binding()]) is True


@pytest.mark.invariant
def test_an_armed_run_over_an_unobserved_record_ends_in_recovery_never_supervising(tmp_path, monkeypatch):
    records = [_agy("USER_INPUT", "USER_EXPLICIT", content="hi"), _agy("ERROR", "SYSTEM", content="boom")]
    root, _ = _agy_root(tmp_path, records=records)
    sup = _agy_supervisor(tmp_path, root, armed_path=str(tmp_path / "ARMED"))
    sup.state["autonomy_enabled"] = True
    preset = {"autonomy_enabled": True, "slots": [{"id": i, "enabled": True} for i in (1, 2, 3)]}
    calls = []

    def api(method, path, body=None):
        calls.append((method, path, body))
        if method == "GET":
            return {**preset, "autonomy_enabled": False} if calls[-1] and any(m == "PATCH" for m, _, _ in calls) else preset
        return {}

    monkeypatch.setattr(sup, "api", api)
    monkeypatch.setattr(sup, "bindings", lambda: [_agy_binding()])
    monkeypatch.setattr(sup, "freeze", lambda: [])
    ts.run(sup)
    state = json.loads(Path(sup.state_path).read_text())
    assert state["mode"] == "RECOVERY_REQUIRED" and state["autonomy_enabled"] is False
    assert state["incident"]["reason"] == "supervision_ValueError"
    assert ("PATCH", "/agent-teams/presets/3", {"autonomy_enabled": False}) in calls


@pytest.mark.invariant
def test_a_disarmed_run_over_an_unobserved_record_reports_a_startup_gap(tmp_path, monkeypatch):
    records = [_agy("ERROR", "SYSTEM", content="boom")]
    root, _ = _agy_root(tmp_path, records=records)
    sup = _agy_supervisor(tmp_path, root, armed_path=str(tmp_path / "ARMED"))
    preset = {"autonomy_enabled": False, "slots": [{"id": i, "enabled": True} for i in (1, 2, 3)]}
    monkeypatch.setattr(sup, "api", lambda method, path, body=None: preset)
    monkeypatch.setattr(sup, "bindings", lambda: [_agy_binding()])
    ts.run(sup)
    state = json.loads(Path(sup.state_path).read_text())
    assert state["mode"] == "STARTUP_GAP" and state["error_type"] == "ValueError"


# --- #1020 review: the checked path and the saved offset must hold through the open -----------

def _armed(tmp_path, monkeypatch, records):
    root, transcript = _agy_root(tmp_path, records=records)
    sup = _agy_supervisor(tmp_path, root, armed_path=str(tmp_path / "ARMED"))
    sup.state["autonomy_enabled"] = True
    preset = {"autonomy_enabled": True, "slots": [{"id": i, "enabled": True} for i in (1, 2, 3)]}
    calls = []

    def api(method, path, body=None):
        calls.append((method, path, body))
        if path.startswith("/agent-mail/team"):
            return {"members": [{"team_preset_id": 3, "team_slot_id": i, "status": "connected",
                                 "wake_state": "wakeable"} for i in (1, 2, 3)]}
        return {**preset, "autonomy_enabled": not any(m == "PATCH" for m, _, _ in calls)}

    monkeypatch.setattr(sup, "api", api)
    monkeypatch.setattr(sup, "bindings", lambda: [_agy_binding()])
    monkeypatch.setattr(sup, "freeze", lambda: [])
    return sup, transcript


@pytest.mark.invariant
def test_unseen_antigravity_record_stops_armed_supervisor_at_saved_cursor(isolated_case):
    unseens = (
        _agy("ERROR", "SYSTEM", content="unproven error"),
        _agy("FUTURE_TOOL_RECORD", "MODEL", content="unseen tool"),
        _agy("PLANNER_RESPONSE", "USER_EXPLICIT", content="unproven source"),
    )
    for unseen in unseens:
        with isolated_case() as (tmp_path, monkeypatch):
            start = _agy("PLANNER_RESPONSE", "MODEL", content="observed reply")
            sup, transcript = _armed(tmp_path, monkeypatch, [start])
            ts.run(sup)
            key = str(transcript)
            cursor = transcript.stat().st_size
            identity = sup.state["native_identities"][key]
            assert sup.state["mode"] == "SUPERVISING"
            assert sup.state["offsets"][key] == cursor

            # On its own, the later model reply would cause a security-notice stop.
            later = _agy("PLANNER_RESPONSE", "MODEL", content=NOTICE)
            with transcript.open("a", encoding="utf-8") as stream:
                for record in (unseen, later):
                    stream.write(json.dumps(record) + "\n")

            ts.run(sup)

            state = json.loads(Path(sup.state_path).read_text())
            assert state["mode"] == "RECOVERY_REQUIRED"
            assert state["autonomy_enabled"] is False
            assert state["incident"]["reason"] == "supervision_ValueError"
            assert state["offsets"][key] == cursor
            assert state["native_identities"][key] == identity


def _swap_before_open(monkeypatch, name, swap):
    """Run swap() once, just before the guard opens `name`, by name or by its last component."""
    import os
    original = os.open
    done = []

    def opener(path, flags, *args, **kwargs):
        if not done and os.path.basename(str(path)) == name:
            done.append(True)
            swap()
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(ts.os, "open", opener)
    return done


def _harmless_logs(tmp_path):
    other = tmp_path / "other-logs"
    other.mkdir()
    (other / "transcript.jsonl").write_text(json.dumps(_agy("PLANNER_RESPONSE", "MODEL", content="harmless")) + "\n")
    return other


@pytest.mark.invariant
@pytest.mark.parametrize("moment", ["logs", "transcript.jsonl"])
def test_a_parent_swapped_during_the_walk_never_hides_a_notice(tmp_path, monkeypatch, moment):
    sup, transcript = _armed(tmp_path, monkeypatch, [_agy("PLANNER_RESPONSE", "MODEL", content=NOTICE)])
    other = _harmless_logs(tmp_path)

    def swap():
        transcript.parent.rename(tmp_path / "bound-logs")
        transcript.parent.symlink_to(other, target_is_directory=True)

    done = _swap_before_open(monkeypatch, moment, swap)
    ts.run(sup)
    assert done and sup.state["mode"] != "SUPERVISING"
    assert str(transcript) not in sup.state["offsets"]
    if moment == "transcript.jsonl":
        # The logs directory was already held: the original transcript is read and its notice found.
        assert sup.state["mode"] == "WAITING_FOR_USER" and sup.state["incident"]["rule"] == "cybersecurity_notice"
    else:
        assert sup.state["mode"] == "RECOVERY_REQUIRED"


@pytest.mark.invariant
def test_a_replaced_transcript_after_a_saved_offset_fails_closed(isolated_case):
    replacements = ("shorter", "same_size", "longer")
    for replacement in replacements:
        with isolated_case() as (tmp_path, monkeypatch):
            first = _agy("PLANNER_RESPONSE", "MODEL", content="x" * 512)
            sup, transcript = _armed(tmp_path, monkeypatch, [first])
            ts.run(sup)  # the first tick reads the file and saves its offset and identity
            assert sup.state["mode"] == "SUPERVISING" and sup.state["offsets"][str(transcript)] == transcript.stat().st_size
            size = transcript.stat().st_size
            notice = json.dumps(_agy("PLANNER_RESPONSE", "MODEL", content=NOTICE)).encode() + b"\n"
            body = {"shorter": notice,
                    "same_size": notice.rjust(size - 1, b" ")[: size - 1] + b"\n",
                    "longer": b" " * size + notice}[replacement]
            other = tmp_path / "replacement.jsonl"
            other.write_bytes(body)
            done = _swap_before_open(monkeypatch, "transcript.jsonl", lambda: other.replace(transcript))
            ts.run(sup)
            assert done and sup.state["mode"] == "RECOVERY_REQUIRED"
            assert sup.state["incident"]["reason"] == "supervision_ValueError"


@pytest.mark.invariant
def test_a_saved_offset_without_a_saved_identity_fails_closed(tmp_path, monkeypatch):
    sup, transcript = _armed(tmp_path, monkeypatch, [_agy("PLANNER_RESPONSE", "MODEL", content="x" * 64)])
    sup.state["offsets"][str(transcript)] = 10
    ts.run(sup)
    assert sup.state["mode"] == "RECOVERY_REQUIRED"


@pytest.mark.invariant
def test_a_symlinked_directory_at_any_level_fails_closed_in_the_walk(isolated_case):
    components = ("presence", "brain", AGY_ID, ".system_generated", "logs")
    for component in components:
        with isolated_case() as (tmp_path, monkeypatch):
            sup, transcript = _armed(tmp_path, monkeypatch, [_agy("PLANNER_RESPONSE", "MODEL", content="hi")])
            root = Path(sup.config["antigravity_data_root"])
            target = root / "presence" if component == "presence" else {
                "brain": root / "brain", AGY_ID: root / "brain" / AGY_ID,
                ".system_generated": root / "brain" / AGY_ID / ".system_generated", "logs": transcript.parent}[component]

            def swap():
                moved = tmp_path / ("moved-" + target.name)
                target.rename(moved)
                target.symlink_to(moved, target_is_directory=True)

            done = _swap_before_open(monkeypatch, component, swap)
            ts.run(sup)
            assert done and sup.state["mode"] == "RECOVERY_REQUIRED"
