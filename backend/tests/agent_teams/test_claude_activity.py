"""Claude native activity fixtures. No harness, credentials, or live database."""
from collections import OrderedDict
import json
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.services import agent_activity_service as activity
from app.services import claude_activity_service as claude
from app.utils.path_utils import convert_path_to_folder_name


@pytest.fixture
def native(tmp_path, monkeypatch):
    return _native_activity(tmp_path, monkeypatch)


def _native_activity(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    cwd = tmp_path / "project"; cwd.mkdir()
    home = tmp_path / "config"
    directory = home / "projects" / convert_path_to_folder_name(str(cwd))
    directory.mkdir(parents=True)
    session = str(uuid4())
    log = directory / (session + ".jsonl")
    proc = tmp_path / "proc"; (proc / "50").mkdir(parents=True)
    (proc / "50" / "cmdline").write_bytes(b"claude\0--resume\0" + session.encode() + b"\0")
    monkeypatch.setattr(claude, "_PROC", proc)
    monkeypatch.setattr(claude, "_home", lambda pid: home)
    ticks = {"value": "1000"}
    monkeypatch.setattr(activity, "_process", lambda pid: ("S", ticks["value"]))
    monkeypatch.setattr(claude, "read_proc_stat", lambda pid: (1, ticks["value"]))
    monkeypatch.setattr(activity, "_process_started_at", lambda start: now - timedelta(seconds=10))

    def row(kind, seconds, **values):
        return {"type": kind, "uuid": str(uuid4()), "sessionId": session,
                "cwd": str(cwd), "isSidechain": False,
                "timestamp": (now + timedelta(seconds=seconds)).isoformat(), **values}
    user = row("user", -4, message={"role": "user", "content": "Complete the assigned fixture."})
    tool = row("assistant", -3, message={"role": "assistant", "stop_reason": "tool_use"})
    result = row("user", -2, message={"role": "user", "content": [{"type": "tool_result"}]})
    end = row("assistant", -1, message={"role": "assistant", "stop_reason": "end_turn"})
    duration = row("system", -.5, subtype="turn_duration", parentUuid=end["uuid"])
    records = [user, tool, result, end, duration]
    def write(rows=None):
        log.write_text("".join(json.dumps(r) + "\n" for r in (records if rows is None else rows)))
    def observe(identity=session, duplicate=False, provenance=None):
        return activity._observe(2, "claude-code", identity,
            [activity.ActivityBinding(50, ticks["value"], str(cwd))], duplicate, now, provenance=provenance)
    write()
    return locals()


@pytest.mark.parametrize("cases", [
    pytest.param((
        (1, 'working'),
        (2, 'working'),
        (3, 'working'),
    ), id="working"),
    pytest.param((
        (4, 'idle'),
        (5, 'idle'),
    ), id="settled"),
])
def test_claude_main_turn_boundaries(tmp_path_factory, cases):
    for count, expected in cases:
        tmp_path = tmp_path_factory.mktemp("claude_main_turn_boundaries")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            native["write"](native["records"][:count])
            result = native["observe"]()
            assert result.state == expected
            assert set(result.model_dump()) == {"slot_id", "state", "reason", "observed_at", "waiting_input"}
            assert str(native["cwd"]) not in result.model_dump_json()


def test_claude_duration_deduplicates_completion(native):
    first, second = {}, {}
    native["write"](native["records"][:4]); a = native["observe"](provenance=first)
    native["write"](); b = native["observe"](provenance=second)
    assert a.observed_at == b.observed_at
    assert first["event_id"] == second["event_id"]
    assert second["event_source"] == "claude_end_turn"


@pytest.mark.invariant
@pytest.mark.parametrize("cases", [
    pytest.param((
        ('S', True, 'idle', 'native_turn_completed', False),
        ('S', True, 'idle', 'native_turn_completed', True),
    ), id="live"),
    pytest.param((
        ('T', True, 'stopped', 'process_stopped', False),
        ('T', True, 'stopped', 'process_stopped', True),
    ), id="stopped"),
    pytest.param((
        ('S', False, 'unknown', 'session_mismatch', False),
        ('S', False, 'unknown', 'session_mismatch', True),
    ), id="wrong-session"),
])
def test_claude_old_completion_requires_a_live_bound_process(tmp_path_factory, cases):
    for process_state, matching, state, reason, with_recap in cases:
        tmp_path = tmp_path_factory.mktemp("claude_old_completion_requires_a_live_bound_process")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            completion_at = native["now"] - timedelta(minutes=30)
            for row in native["records"]:
                row["timestamp"] = (datetime.fromisoformat(row["timestamp"]) - timedelta(minutes=30)
                                    + timedelta(seconds=1)).isoformat()
            if with_recap:
                native["records"].append(native["row"]("system", -27 * 60, subtype="away_summary",
                    parentUuid=native["duration"]["uuid"]))
            native["write"]()
            monkeypatch.setattr(activity, "_process_started_at", lambda start: completion_at - timedelta(minutes=5))
            monkeypatch.setattr(activity, "_process", lambda pid: (process_state, "1000"))
            provenance = {}
            result = native["observe"](identity=native["session"] if matching else str(uuid4()), provenance=provenance)
            assert (result.state, result.reason) == (state, reason)
            if state == "idle":
                assert result.observed_at == completion_at
                assert provenance["event_source"] == "claude_end_turn"


def test_claude_recap_without_a_completed_turn_cannot_report_idle(native):
    recap = native["row"]("system", 0, subtype="away_summary", parentUuid=native["user"]["uuid"])
    native["write"]([native["user"], recap])
    provenance = {}
    result = native["observe"](provenance=provenance)
    assert (result.state, result.reason) == ("unknown", "native_event_unsupported")
    assert "event_source" not in provenance


@pytest.mark.invariant
@pytest.mark.parametrize("cases", [
    pytest.param((
        (0, {'sessionId': 'other-session'}, 'session_mismatch'),
        (0, {'cwd': '/different'}, 'session_mismatch'),
    ), id="binding-mismatch"),
    pytest.param((
        (-2, {}, 'observation_invalid'),
    ), id="out-of-order"),
])
def test_claude_recap_must_pass_the_existing_binding_checks(tmp_path_factory, cases):
    for seconds, fields, reason in cases:
        tmp_path = tmp_path_factory.mktemp("claude_recap_must_pass_the_existing_binding_checks")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            recap = native["row"]("system", seconds, subtype="away_summary", **fields)
            native["write"](native["records"] + [recap])
            result = native["observe"]()
            assert (result.state, result.reason) == ("unknown", reason)


@pytest.mark.invariant
def test_claude_invalid_record_is_unknown(tmp_path_factory):
    cases = (
        ('sessionId', str(uuid4())),
        ('cwd', '/different'),
        ('timestamp', '2099-01-01T00:00:00Z'),
    )
    for field, value in cases:
        tmp_path = tmp_path_factory.mktemp("claude_invalid_record_is_unknown")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            native["end"][field] = value; native["write"]()
            assert native["observe"]().state == "unknown"


@pytest.mark.invariant
def test_claude_uuid_must_be_bound_as_an_option(tmp_path_factory):
    cases = (
        b'claude\x00prompt UUID\x00',
        b'node\x00--resume\x00UUID\x00',
        b'claude\x00--resume\x00other\x00',
        b'claude\x00--\x00--resume\x00UUID\x00',
    )
    for argv in cases:
        tmp_path = tmp_path_factory.mktemp("claude_uuid_must_be_bound_as_an_option")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            (native["proc"] / "50" / "cmdline").write_bytes(argv.replace(b"UUID",native["session"].encode()))
            assert native["observe"]().reason == "session_mismatch"


@pytest.mark.invariant
def test_claude_duplicate_and_missing_identity_are_unknown(native):
    assert native["observe"](duplicate=True).reason == "duplicate_native_identity"
    assert native["observe"](identity=None).reason == "session_identity_unavailable"


@pytest.mark.invariant
def test_claude_inherited_completion_is_not_current(native):
    for row in native["records"]:
        row["timestamp"] = (native["now"] - timedelta(seconds=100)).isoformat()
    native["write"]()
    assert native["observe"]().state == "unknown"


def test_claude_stale_working_is_unknown(native):
    native["user"]["timestamp"] = (native["now"] - timedelta(seconds=200)).isoformat()
    native["write"]([native["user"]])
    # The current process predates the stale turn.
    from unittest.mock import patch
    with patch.object(activity,"_process_started_at",return_value=native["now"] - timedelta(seconds=300)):
        assert native["observe"]().reason == "native_event_stale"


def test_claude_other_completion_cannot_settle_main_turn(tmp_path_factory):
    cases = (
        'isSidechain',
        'isReplay',
    )
    for flag in cases:
        tmp_path = tmp_path_factory.mktemp("claude_other_completion_cannot_settle_main_turn")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            native["end"][flag] = True
            native["write"](native["records"][:4])
            assert native["observe"]().state == "working"


def test_claude_new_turn_invalidates_prior_completion(native):
    native["write"](native["records"]+[native["row"]("user",0,message={"role":"user","content":"Next fixture."})])
    assert native["observe"]().state == "working"


def test_claude_unsupported_system_event_invalidates_prior_completion(native):
    native["write"](native["records"]+[native["row"]("system",0,subtype="input_requested")])
    metadata = {}; result = native["observe"](provenance=metadata)
    assert result.state == "unknown" and metadata.get("event_source") is None


def test_claude_tool_result_without_start_does_not_settle(native):
    native["write"]([native["result"],native["end"],native["duration"]])
    assert native["observe"]().state == "unknown"


def test_claude_interruption_is_not_successful_completion(native):
    native["write"]([native["user"],native["row"]("user",0,message={"role":"user","content":"[Request interrupted by user]"})])
    metadata = {}; result = native["observe"](provenance=metadata)
    assert result.reason == "native_turn_interrupted" and metadata.get("event_source") is None


def test_claude_partial_record_is_unknown(native):
    native["log"].write_text(native["log"].read_text().rstrip("\n"))
    assert native["observe"]().reason == "observation_incomplete"


@pytest.mark.invariant
def test_claude_world_writable_log_is_unknown(native):
    native["log"].chmod(0o666)
    assert native["observe"]().state == "unknown"


def test_claude_workspace_subdirectory_keeps_main_turn(tmp_path_factory):
    cases = (
        (3, 'working'),
        (5, 'idle'),
    )
    for count, state in cases:
        tmp_path = tmp_path_factory.mktemp("claude_workspace_subdirectory_keeps_main_turn")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            backend = native["cwd"] / "backend"
            backend.mkdir()
            for row in native["records"][1:4]:
                row["cwd"] = str(backend)
            native["write"](native["records"][:count])
            assert native["observe"]().state == state


@pytest.mark.invariant
def test_claude_relative_cwd_is_not_bound_to_workspace(native):
    native["end"]["cwd"] = "backend"
    native["write"]()
    assert native["observe"]().state == "unknown"


@pytest.mark.invariant
@pytest.mark.parametrize("cached", [False, True])
def test_claude_subdirectory_symlink_outside_workspace_is_unknown(native, monkeypatch, cached):
    outside = native["cwd"].parent / "outside"
    outside.mkdir()
    link = native["cwd"] / "linked"
    link.mkdir()
    native["end"]["cwd"] = str(link)
    if cached:
        _turn_beyond_history_limit(native, monkeypatch, completed=True)
        proven, _ = _observe_until_proven(native, _track_reads(monkeypatch))
        assert proven.state == "idle"
    else:
        native["write"]()
    link.rmdir()
    link.symlink_to(outside, target_is_directory=True)

    provenance = {}
    result = native["observe"](provenance=provenance)
    assert (result.state, result.reason) == ("unknown", "session_mismatch")
    assert "event_source" not in provenance


def _long_turn(native, *, completed=False):
    result = dict(native["result"])
    result["message"] = {"role": "user", "content": [
        {"type": "tool_result", "content": "x" * (2 * claude._TAIL_BYTES)},
    ]}
    rows = [native["user"], native["tool"], result]
    if completed:
        rows += [native["end"], native["duration"]]
    else:
        rows.append(native["row"]("assistant", -1,
                    message={"role": "assistant", "stop_reason": "tool_use"}))
    native["write"](rows)
    return rows


def test_claude_long_turn_keeps_proven_start(tmp_path_factory):
    cases = (
        (False, 'working'),
        (True, 'idle'),
    )
    for completed, state in cases:
        tmp_path = tmp_path_factory.mktemp("claude_long_turn_keeps_proven_start")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            _long_turn(native, completed=completed)
            assert native["log"].stat().st_size > claude._TAIL_BYTES
            metadata = {}
            result = native["observe"](provenance=metadata)
            assert result.state == state
            if completed:
                assert result.reason == "native_turn_completed"
                assert metadata["event_source"] == "claude_end_turn"
            else:
                assert result.reason == "native_progress"
                assert metadata.get("event_source") is None


@pytest.mark.invariant
@pytest.mark.parametrize("field,value", [
    pytest.param("sessionId", str(uuid4()), id="sessionId-other"), ("cwd", "/different"),
    ("timestamp", "2099-01-01T00:00:00Z"),
])
def test_claude_lookback_start_must_keep_its_binding(native, field, value):
    native["user"][field] = value
    _long_turn(native)
    assert native["observe"]().state == "unknown"


def test_claude_lookback_cannot_use_other_turn_start(tmp_path_factory):
    cases = (
        'isSidechain',
        'isReplay',
    )
    for flag in cases:
        tmp_path = tmp_path_factory.mktemp("claude_lookback_cannot_use_other_turn_start")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            native["user"][flag] = True
            _long_turn(native, completed=True)
            metadata = {}
            assert native["observe"](provenance=metadata).state == "unknown"
            assert metadata.get("event_source") is None


def test_claude_lookback_does_not_cross_unsupported_event(native):
    rows = _long_turn(native)
    rows.insert(1, native["row"]("system", -3.5, subtype="input_requested"))
    native["write"](rows)
    assert native["observe"]().state == "unknown"


def test_claude_lookback_does_not_accept_stale_progress(native, monkeypatch):
    rows = _long_turn(native)
    for row in rows:
        row["timestamp"] = (native["now"] - timedelta(seconds=200)).isoformat()
    native["write"](rows)
    monkeypatch.setattr(activity, "_process_started_at",
                        lambda start: native["now"] - timedelta(seconds=300))
    assert native["observe"]().reason == "native_event_stale"


def _track_reads(monkeypatch, callback=None):
    original = claude.os.fdopen
    reads = []

    class TrackedStream:
        def __init__(self, *args, **kwargs):
            self.stream = original(*args, **kwargs)

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def fileno(self):
            return self.stream.fileno()

        def seek(self, offset):
            return self.stream.seek(offset)

        def read(self, size):
            value = self.stream.read(size)
            reads.append(len(value))
            if callback:
                callback(len(reads))
            return value

    monkeypatch.setattr(claude.os, "fdopen", TrackedStream)
    return reads


def test_claude_lookback_byte_budget_stays_unknown(native, monkeypatch):
    monkeypatch.setattr(claude, "_TAIL_BYTES", 512)
    monkeypatch.setattr(claude, "_MAX_HISTORY_BYTES", 4096)
    result = dict(native["result"])
    result["message"] = {"role": "user", "content": [
        {"type": "tool_result", "content": "x" * 8192},
    ]}
    native["write"]([native["user"], native["tool"], result,
                     native["end"], native["duration"]])
    reads = _track_reads(monkeypatch)
    metadata = {}
    observed = native["observe"](provenance=metadata)
    assert observed.state == "unknown" and observed.reason == "native_history_limit"
    assert sum(reads) == claude._MAX_HISTORY_BYTES
    assert len(reads) <= 8
    assert metadata.get("event_source") is None
    for _ in range(3):
        start = len(reads)
        assert native["observe"]().reason == "native_history_limit"
        assert sum(reads[start:]) <= claude._MAX_HISTORY_BYTES


def _turn_beyond_history_limit(native, monkeypatch, *, completed):
    monkeypatch.setattr(claude, "_TAIL_BYTES", 512)
    monkeypatch.setattr(claude, "_MAX_HISTORY_BYTES", 4096)
    progress = [native["row"]("user", -2, message={"role": "user", "content": [
        {"type": "tool_result", "content": "x" * 512},
    ]}) for _ in range(12)]
    rows = [native["user"], native["tool"], *progress]
    if completed:
        rows.extend([native["end"], native["duration"]])
    native["write"](rows)
    assert native["log"].stat().st_size > 2 * claude._MAX_HISTORY_BYTES


def _observe_until_proven(native, reads):
    for _ in range(12):
        start = len(reads)
        provenance = {}
        result = native["observe"](provenance=provenance)
        assert sum(reads[start:]) <= claude._MAX_HISTORY_BYTES
        if result.state != "unknown":
            return result, provenance
        assert result.reason == "native_history_limit"
        assert "event_source" not in provenance
    pytest.fail("The fixture's full turn was never proved within the observation budget")


@pytest.mark.invariant
@pytest.mark.parametrize("completed", [True, False])
def test_claude_long_snapshot_requires_ordered_proof(native, monkeypatch, completed):
    _turn_beyond_history_limit(native, monkeypatch, completed=completed)
    estimated_start = native["now"] - timedelta(seconds=10)
    jitter = iter(range(0, 100, 2))
    monkeypatch.setattr(activity, "_process_started_at",
                        lambda start: estimated_start + timedelta(milliseconds=next(jitter)))
    reads = _track_reads(monkeypatch)

    result, provenance = _observe_until_proven(native, reads)

    if completed:
        assert (result.state, result.reason) == ("idle", "native_turn_completed")
        assert result.observed_at == datetime.fromisoformat(native["end"]["timestamp"])
        assert provenance["event_source"] == "claude_end_turn"
        before = len(reads)
        again = {}
        assert native["observe"](provenance=again) == result
        assert again["event_id"] == provenance["event_id"]
        assert len(reads) == before
    else:
        assert (result.state, result.reason) == ("working", "native_progress")
        assert "event_source" not in provenance


@pytest.mark.invariant
def test_claude_long_snapshot_requires_fresh_proof_after_restart(native, monkeypatch):
    _turn_beyond_history_limit(native, monkeypatch, completed=True)
    reads = _track_reads(monkeypatch)
    original, original_provenance = _observe_until_proven(native, reads)
    assert original.state == "idle"

    # A restarted controller has no in-memory state, while Claude and its log remain in place.
    monkeypatch.setattr(claude, "_RECOVERY", OrderedDict())
    assert native["observe"]().reason == "native_history_limit"
    rebuilt, rebuilt_provenance = _observe_until_proven(native, reads)
    assert rebuilt == original
    assert rebuilt_provenance["event_id"] == original_provenance["event_id"]

    # A new long turn can already be running when the controller comes back.
    with native["log"].open("a") as stream:
        prompt = native["row"]("user", -.4, message={"role": "user", "content": "More fixture work."})
        stream.write(json.dumps(prompt) + "\n")
        for _ in range(12):
            progress = native["row"]("assistant", -.1, message={
                "role": "assistant", "stop_reason": "tool_use", "content": "x" * 512,
            })
            stream.write(json.dumps(progress) + "\n")
    monkeypatch.setattr(claude, "_RECOVERY", OrderedDict())
    assert native["observe"]().reason == "native_history_limit"
    current, current_provenance = _observe_until_proven(native, reads)
    assert current.state == "working"
    assert "event_source" not in current_provenance


@pytest.mark.invariant
@pytest.mark.parametrize("change", ["replace", "truncate", "rewrite", "process", "cutoff"])
def test_claude_changed_binding_drops_retained_proof(native, monkeypatch, change):
    _turn_beyond_history_limit(native, monkeypatch, completed=True)
    reads = _track_reads(monkeypatch)
    original, _ = _observe_until_proven(native, reads)
    assert original.state == "idle"
    log = native["log"]
    if change == "replace":
        replacement = log.with_suffix(".replacement")
        replacement.write_bytes(log.read_bytes())
        replacement.replace(log)
    elif change == "truncate":
        native["write"]()
    elif change == "process":
        native["ticks"]["value"] = "2000"
    elif change == "cutoff":
        monkeypatch.setattr(activity, "_process_started_at", lambda start: native["now"] - timedelta(seconds=3))
    else:
        original_stat = log.stat()
        log.write_bytes(log.read_bytes().replace(b"xxx", b"yyy", 1))
        os.utime(log, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

    provenance = {}
    result = native["observe"](provenance=provenance)
    assert (result.state, result.reason) == ("unknown", "binding_changed")
    assert "event_source" not in provenance


@pytest.mark.invariant
def test_claude_file_change_during_lookback_is_unknown(native, monkeypatch):
    _long_turn(native)

    def change_on_second_read(count):
        if count == 2:
            with native["log"].open("a") as stream:
                stream.write(json.dumps(native["row"]("user", 0,
                    message={"role": "user", "content": "Next fixture."})) + "\n")

    reads = _track_reads(monkeypatch, change_on_second_read)
    assert native["observe"]().reason == "binding_changed"
    assert len(reads) > 1


def test_claude_prior_turn_order_does_not_poison_new_turn(tmp_path_factory):
    cases = (
        (False, 'working'),
        (True, 'idle'),
    )
    for completed, state in cases:
        tmp_path = tmp_path_factory.mktemp("claude_prior_turn_order_does_not_poison_new_turn")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            earlier_prompt = native["row"]("user", -8,
                message={"role": "user", "content": "Earlier fixture."})
            earlier_tool = native["row"]("assistant", -6,
                message={"role": "assistant", "stop_reason": "tool_use"})
            earlier_result = native["row"]("user", -7,
                message={"role": "user", "content": [{"type": "tool_result"}]})
            earlier_end = native["row"]("assistant", -5,
                message={"role": "assistant", "stop_reason": "end_turn"})
            current = native["records"] if completed else native["records"][:3]
            native["write"]([earlier_prompt, earlier_tool, earlier_result, earlier_end] + current)
            assert native["observe"]().state == state


def test_claude_current_turn_order_still_refuses(native):
    native["result"]["timestamp"] = native["user"]["timestamp"]
    native["write"]()
    assert native["observe"]().reason == "observation_invalid"


def test_claude_latest_mismatched_prompt_does_not_reuse_prior_turn(native):
    prompt = native["row"]("user", 0, sessionId=str(uuid4()),
        message={"role": "user", "content": "Other fixture."})
    native["write"](native["records"] + [prompt])
    metadata = {}
    assert native["observe"](provenance=metadata).reason == "session_mismatch"
    assert metadata.get("event_source") is None


def test_claude_first_turn_with_launch_uuid_is_observed(native):
    (native["proc"] / "50" / "cmdline").write_bytes(
        b"claude\0--session-id\0" + native["session"].encode() + b"\0")
    native["write"]([native["user"]])
    result = native["observe"]()
    assert (result.state, result.reason) == ("working", "native_turn_started")


# ---- compact_boundary and informational keep the state (#1072) -----------------------------------------
#
# The two real shapes below are the key sets of the events in Claude Code 2.1.292 transcripts (read as key
# names and types only). The values are sanitized fixture values, not transcript content.
_REAL_SHAPES = {
    "compact_boundary": lambda: {
        "content": "Conversation compacted", "level": "info", "logicalParentUuid": str(uuid4()), "parentUuid": None,
        "compactMetadata": {"trigger": "auto", "preTokens": 1, "postTokens": 1, "durationMs": 1,
                            "cumulativeDroppedTokens": 0, "preCompactDiscoveredTools": [], "precomputed": False,
                            "preservedMessages": 0, "preservedSegment": {}},
    },
    "informational": lambda: {"content": "A notice", "level": "notice", "isMeta": False, "parentUuid": str(uuid4())},
}
_KEEPING = ["compact_boundary", "informational"]


def _shaped(native, subtype, seconds, **overrides):
    values = {"userType": "external", "entrypoint": "cli", "gitBranch": "main", "slug": "fixture",
              "version": "2.1.292", **_REAL_SHAPES[subtype](), **overrides}
    return native["row"]("system", seconds, subtype=subtype, **values)


def _observed(native, rows):
    native["write"](rows)
    provenance = {}
    return native["observe"](provenance=provenance), provenance


def _view(result):
    return result.state, result.reason, result.observed_at


# (rows of the turn before the event, the event's time, the rows after it)
_POSITIONS = {
    "after the prompt": (1, -3.5),
    "after a tool call": (2, -2.5),
    "after a tool result": (3, -1.5),
    "after the final answer": (4, -.8),
    "after the settled turn": (5, 0),
}


@pytest.mark.parametrize("cases", [
    pytest.param((
        ('after the prompt', 'compact_boundary'),
        ('after the prompt', 'informational'),
        ('after a tool call', 'compact_boundary'),
        ('after a tool call', 'informational'),
        ('after a tool result', 'compact_boundary'),
        ('after a tool result', 'informational'),
    ), id="working-turn"),
    pytest.param((
        ('after the final answer', 'compact_boundary'),
        ('after the final answer', 'informational'),
        ('after the settled turn', 'compact_boundary'),
        ('after the settled turn', 'informational'),
    ), id="completed-turn"),
])
def test_claude_compact_and_informational_events_keep_the_state(tmp_path_factory, cases):
    for position, subtype in cases:
        tmp_path = tmp_path_factory.mktemp("claude_compact_and_informational_events_keep_the_state")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            count, seconds = _POSITIONS[position]
            records = native["records"]
            plain, _ = _observed(native, records[:count])
            with_event, _ = _observed(native, records[:count] + [_shaped(native, subtype, seconds)])

            assert with_event.state != "unknown"
            assert _view(with_event) == _view(plain)


def test_claude_event_between_the_final_answer_and_its_duration_keeps_the_completion(tmp_path_factory):
    cases = (
        'compact_boundary',
        'informational',
    )
    for subtype in cases:
        tmp_path = tmp_path_factory.mktemp("claude_event_between_the_final_answer_and_its_duration_keeps_the_completion")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            records = native["records"]
            plain, plain_provenance = _observed(native, records)
            rows = records[:4] + [_shaped(native, subtype, -.8)] + records[4:]
            with_event, provenance = _observed(native, rows)

            assert (with_event.state, with_event.reason) == ("idle", "native_turn_completed")
            assert provenance["event_source"] == "claude_end_turn"
            assert provenance["event_id"] == plain_provenance["event_id"]


def test_claude_several_kept_events_in_a_row_keep_the_state(native):
    records = native["records"]
    plain, _ = _observed(native, records[:3])
    rows = records[:3] + [_shaped(native, "compact_boundary", -1.9), _shaped(native, "informational", -1.8),
                          _shaped(native, "compact_boundary", -1.7), _shaped(native, "informational", -1.6)]
    with_events, _ = _observed(native, rows)

    assert _view(with_events) == _view(plain)


def test_claude_a_kept_event_does_not_move_the_idle_time(tmp_path_factory):
    """A notice or a compaction record is not member activity: idle_since must not move."""
    cases = (
        'compact_boundary',
        'informational',
    )
    for subtype in cases:
        tmp_path = tmp_path_factory.mktemp("claude_a_kept_event_does_not_move_the_idle_time")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            plain, _ = _observed(native, native["records"])
            later, _ = _observed(native, native["records"] + [_shaped(native, subtype, 0)])

            assert later.state == "idle" and later.observed_at == plain.observed_at


def test_claude_other_system_subtypes_still_give_unknown(tmp_path_factory):
    cases = (
        'input_requested',
        'api_error',
        'a_future_subtype',
    )
    for subtype in cases:
        tmp_path = tmp_path_factory.mktemp("claude_other_system_subtypes_still_give_unknown")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            rows = native["records"] + [native["row"]("system", 0, subtype=subtype)]
            result, provenance = _observed(native, rows)

            assert (result.state, result.reason) == ("unknown", "native_event_unsupported")
            assert provenance.get("event_source") is None


@pytest.mark.invariant
@pytest.mark.parametrize("cases", [
    pytest.param((
        ('sessionId', str(uuid4()), 'session_mismatch', 'compact_boundary'),
        ('sessionId', str(uuid4()), 'session_mismatch', 'informational'),
    ), id="wrong-session"),
    pytest.param((
        ('cwd', '/different', 'session_mismatch', 'compact_boundary'),
        ('cwd', '/different', 'session_mismatch', 'informational'),
    ), id="wrong-workspace"),
    pytest.param((
        ('timestamp', '2099-01-01T00:00:00Z', 'observation_invalid', 'compact_boundary'),
        ('timestamp', '2099-01-01T00:00:00Z', 'observation_invalid', 'informational'),
    ), id="invalid-timestamp"),
])
def test_claude_a_kept_event_is_validated_before_it_is_ignored(tmp_path_factory, cases):
    """Validation comes first: a kept subtype from another session, another cwd or the future is not trusted."""
    for field, value, reason, subtype in cases:
        tmp_path = tmp_path_factory.mktemp("claude_a_kept_event_is_validated_before_it_is_ignored")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            event = _shaped(native, subtype, -.8, **{field: value})
            result, _ = _observed(native, native["records"][:4] + [event])

            assert (result.state, result.reason) == ("unknown", reason)


def test_claude_a_kept_event_older_than_the_last_real_event_is_invalid(tmp_path_factory):
    cases = (
        'compact_boundary',
        'informational',
    )
    for subtype in cases:
        tmp_path = tmp_path_factory.mktemp("claude_a_kept_event_older_than_the_last_real_event_is_invalid")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            event = _shaped(native, subtype, -1.5)  # earlier than the final answer, but written after it
            result, _ = _observed(native, native["records"][:4] + [event])

            assert (result.state, result.reason) == ("unknown", "observation_invalid")


def test_claude_a_kept_event_in_a_side_chain_is_ignored_as_before(tmp_path_factory):
    cases = (
        'compact_boundary',
        'informational',
    )
    for subtype in cases:
        tmp_path = tmp_path_factory.mktemp("claude_a_kept_event_in_a_side_chain_is_ignored_as_before")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            plain, _ = _observed(native, native["records"][:2])
            side, _ = _observed(native, native["records"][:2] + [_shaped(native, subtype, -2.5, isSidechain=True)])

            assert _view(side) == _view(plain)


def test_claude_a_kept_event_does_not_refresh_a_stale_working_turn(tmp_path_factory):
    """The known limit. A kept event does not move observed_at, so a working turn whose last real event is
    older than the staleness window still reads as stale, even if a compaction was just recorded."""
    cases = (
        'compact_boundary',
        'informational',
    )
    for subtype in cases:
        tmp_path = tmp_path_factory.mktemp("claude_a_kept_event_does_not_refresh_a_stale_working_turn")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            from unittest.mock import patch

            native["user"]["timestamp"] = (native["now"] - timedelta(seconds=200)).isoformat()
            native["write"]([native["user"], _shaped(native, subtype, -1)])
            with patch.object(activity, "_process_started_at", return_value=native["now"] - timedelta(seconds=300)):
                assert native["observe"]().reason == "native_event_stale"


# ---- the ordering fence includes kept events (review 5940065622) ----------------------------------------


@pytest.mark.invariant
def test_claude_kept_event_times_cannot_go_backward(tmp_path_factory):
    for check in (
        _check_claude_a_kept_event_then_an_earlier_kept_event_is_out_of_order,
        _check_claude_a_kept_event_then_an_earlier_real_event_is_out_of_order,
    ):
        tmp_path = tmp_path_factory.mktemp("claude_kept_event_times_cannot_go_backward")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            check(native)


def _check_claude_a_kept_event_then_an_earlier_kept_event_is_out_of_order(native):
    """V1's first sequence: prompt, a kept event at a later time, then another kept event at an earlier time."""
    rows = [native["user"], _shaped(native, "compact_boundary", -1), _shaped(native, "informational", -2)]
    result, _ = _observed(native, rows)

    assert (result.state, result.reason) == ("unknown", "observation_invalid")


def _check_claude_a_kept_event_then_an_earlier_real_event_is_out_of_order(native):
    """V1's second sequence: prompt, a kept event at a later time, then an assistant event at an earlier time."""
    rows = [native["user"], _shaped(native, "compact_boundary", -1), native["tool"]]  # user -4, kept -1, tool -3
    result, _ = _observed(native, rows)

    assert (result.state, result.reason) == ("unknown", "observation_invalid")


def test_claude_two_kept_events_out_of_order_are_invalid_in_either_order(tmp_path_factory):
    cases = (
        ('compact_boundary', 'informational'),
        ('informational', 'compact_boundary'),
    )
    for first, second in cases:
        tmp_path = tmp_path_factory.mktemp("claude_two_kept_events_out_of_order_are_invalid_in_either_order")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            rows = native["records"][:3] + [_shaped(native, first, -1.5), _shaped(native, second, -1.7)]
            result, _ = _observed(native, rows)

            assert (result.state, result.reason) == ("unknown", "observation_invalid")


def test_claude_a_real_event_after_a_kept_event_in_order_still_passes(tmp_path_factory):
    """The fence only refuses going backward. A later row after a kept row is fine and keeps the state."""
    cases = (
        'compact_boundary',
        'informational',
    )
    for subtype in cases:
        tmp_path = tmp_path_factory.mktemp("claude_a_real_event_after_a_kept_event_in_order_still_passes")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            records = native["records"]
            plain, _ = _observed(native, records[:3])
            rows = records[:2] + [_shaped(native, subtype, -2.5), records[2]]  # user -4, tool -3, kept -2.5, result -2
            result, _ = _observed(native, rows)

            assert _view(result) == _view(plain)


def test_claude_a_kept_event_with_the_same_time_as_the_last_real_event_is_in_order(tmp_path_factory):
    cases = (
        'compact_boundary',
        'informational',
    )
    for subtype in cases:
        tmp_path = tmp_path_factory.mktemp("claude_a_kept_event_with_the_same_time_as_the_last_real_event_is_in_order")
        with pytest.MonkeyPatch.context() as monkeypatch:
            native = _native_activity(tmp_path, monkeypatch)
            records = native["records"]
            plain, _ = _observed(native, records[:4])
            same_time = _shaped(native, subtype, -1)  # the final answer is at -1
            result, _ = _observed(native, records[:4] + [same_time])

            assert _view(result) == _view(plain)


def _split_final_message(native, *, second_message_id="msg-final", first_message_id="msg-final", second_stop="end_turn"):
    """The final message written as two rows, one per content block (#1205, Claude Code 2.1.292)."""
    thinking = native["row"]("assistant", -1, message={
        "id": first_message_id, "role": "assistant", "stop_reason": "end_turn", "content": [{"type": "thinking"}]})
    text = native["row"]("assistant", -.8, parentUuid=thinking["uuid"], message={
        "id": second_message_id, "role": "assistant", "stop_reason": second_stop, "content": [{"type": "text"}]})
    duration = native["row"]("system", -.5, subtype="turn_duration", parentUuid=text["uuid"])
    native["write"]([native["user"], native["tool"], native["result"], thinking, text, duration])


def test_claude_final_message_split_into_rows_settles_idle(native):
    _split_final_message(native)
    metadata = {}
    result = native["observe"](provenance=metadata)
    assert (result.state, result.reason) == ("idle", "native_turn_completed")
    assert metadata["event_source"] == "claude_end_turn"


def test_claude_end_turn_from_another_message_cannot_continue_a_settled_turn(native):
    _split_final_message(native, second_message_id="msg-other")
    assert native["observe"]().state != "idle"


def test_claude_split_final_message_keeps_one_settlement_identity(native):
    # Reading between the two rows and after them must name the same completion (no double settlement).
    thinking = native["row"]("assistant", -1, message={
        "id": "msg-final", "role": "assistant", "stop_reason": "end_turn", "content": [{"type": "thinking"}]})
    text = native["row"]("assistant", -.8, parentUuid=thinking["uuid"], message={
        "id": "msg-final", "role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text"}]})
    head = [native["user"], native["tool"], native["result"], thinking]
    first, second = {}, {}
    native["write"](head); native["observe"](provenance=first)
    native["write"](head + [text]); native["observe"](provenance=second)
    assert first["event_id"] == second["event_id"]


@pytest.mark.invariant
@pytest.mark.parametrize("change", [
    {"second_stop": "tool_use"},                             # the next block does not end the turn
    {"first_message_id": "", "second_message_id": ""},       # no usable message identity
    {"first_message_id": 7, "second_message_id": 7},
])
def test_claude_continuation_must_be_an_end_turn_block_of_an_identified_message(native, change):
    # #1205 review: only another end_turn block of the same, identified message keeps the completion.
    _split_final_message(native, **change)
    assert native["observe"]().state != "idle"
