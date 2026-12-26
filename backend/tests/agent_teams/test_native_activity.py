"""Native observation fixtures. No harness, credentials or live database."""
from contextlib import contextmanager
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import update

from tests.agent_teams.test_github_verification_service import _database

from app.services import agent_activity_service as activity
from app.services import pi_activity_service as pi
from app.services.wake_followup_service import wake_followup_service
from app.models.database import (
    AgentPaneBinding, AgentTeamPreset, AgentTeamSlot, MailAgentSession,
    MailPaneLifecycle, MailTeamMember,
)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_bounded_activity_inputs_refuse_each_complete_query_on_overflow():
    for overflow_query in (0, 1, 2, 3):
        from types import SimpleNamespace
        statements = []

        class Database:
            async def execute(self, statement):
                statements.append(statement)
                assert statement._limit_clause.value == 3
                values = [(None,)] * 3 if len(statements) - 1 == overflow_query else []
                return SimpleNamespace(all=lambda: values)

        with pytest.raises(ValueError, match="activity_context_limit"):
            await activity._team_inputs(Database(), 1, 2)
        assert len(statements) == overflow_query + 1
        if overflow_query > 0:
            # Duplicate UUID evidence remains global, including disabled slots.
            query = str(statements[1])
            assert "preset_id" not in query and "enabled" not in query


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_bounded_native_worker_keeps_capacity_after_response_timeout(monkeypatch):
    import asyncio
    import threading

    started = {team: threading.Event() for team in (1, 2, 3)}
    release = {team: threading.Event() for team in (1, 2, 3)}
    calls = []
    team_one_provider = "pi-cli"

    async def inputs(_db, preset_id, *args):
        provider = team_one_provider if preset_id == 1 else "pi-cli"
        return [(preset_id, provider, None, [], False)]

    def observe(slot_id, _provider, _session, _bindings, _duplicate, now, *, provenance):
        calls.append(slot_id)
        started[slot_id].set()
        assert release[slot_id].wait(4)
        return activity.AgentActivityObservation(
            slot_id=slot_id, state="unknown", reason="observation_unavailable", observed_at=now,
        )

    monkeypatch.setattr(activity, "_team_inputs", inputs)
    monkeypatch.setattr(activity, "_observe", observe)
    private = asyncio.create_task(activity.observe_private_team(None, 1, 256, record_observation=False))
    try:
        assert await asyncio.to_thread(started[1].wait, 1)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(private, .01)

        public = asyncio.create_task(activity.observe_team(None, 1, max_input_rows=256,
            include_agent_status=False, persist_identities=False, record_input_waits=False))
        other_team = asyncio.create_task(activity.observe_private_team(None, 2, 256, record_observation=False))
        assert await asyncio.to_thread(started[2].wait, 1)
        assert calls == [1, 2]
        with pytest.raises(activity.NativeObservationBusy, match="activity_observation_busy"):
            await activity.observe_private_team(None, 3, 256, record_observation=False)
        team_one_provider = "codex-cli"
        with pytest.raises(activity.NativeObservationBusy, match="activity_observation_busy"):
            await activity.observe_private_team(None, 1, 256, record_observation=False)
        team_one_provider = "pi-cli"
        assert calls == [1, 2]

        # When team 2 finishes, team 3 can occupy that slot while team 1 is still running.
        release[2].set()
        assert (await other_team)[2].state == "unknown"
        third = asyncio.create_task(activity.observe_private_team(None, 3, 256, record_observation=False))
        assert await asyncio.to_thread(started[3].wait, 1)
        assert not public.done() and calls == [1, 2, 3]
        release[1].set()
        release[3].set()
        assert (await public).slots[0].slot_id == 1
        assert (await third)[3].state == "unknown"
    finally:
        for event in release.values():
            event.set()
    again = await activity.observe_private_team(None, 1, 256, record_observation=False)
    assert again[1].state == "unknown" and calls == [1, 2, 3, 1]


@pytest.fixture
def isolated_case(tmp_path_factory):
    @contextmanager
    def create(setup):
        with pytest.MonkeyPatch.context() as monkeypatch:
            state = setup(tmp_path_factory.mktemp("native-case"), monkeypatch)
            yield state, monkeypatch

    return create


@pytest.fixture
def native(tmp_path, monkeypatch):
    return _make_native(tmp_path, monkeypatch)


def _make_native(tmp_path, monkeypatch):
    cwd = tmp_path / "project"
    cwd.mkdir()
    directory = tmp_path / "sessions"
    directory.mkdir()
    proc = tmp_path / "proc"
    now = datetime.now(timezone.utc)
    pane_pid, native_pid = 50000, 50010
    pane_start, native_start = "1000", "1001"

    def process(pid, parent, start, state="S", command=b"pi\0"):
        path = proc / str(pid)
        path.mkdir(parents=True, exist_ok=True)
        fields = [state, str(parent)] + ["0"] * 17 + [start]
        (path / "stat").write_text(f"{pid} (pi worker) " + " ".join(fields))
        (path / "cmdline").write_bytes(command)
        if not (path / "cwd").exists():
            (path / "cwd").symlink_to(cwd, target_is_directory=True)

    process(pane_pid, 1, pane_start, command=b"zsh\0")
    process(native_pid, pane_pid, native_start)
    monkeypatch.setattr(pi, "_PROC", proc)
    monkeypatch.setattr(activity, "_PROC", proc)
    monkeypatch.setattr(pi, "pi_session_directory", lambda project: directory)
    monkeypatch.setattr(activity, "_process", lambda pid: (pi._process(pid)[0], pi._process(pid)[2]))
    monkeypatch.setattr(activity, "_process_started_at", lambda start: now - timedelta(seconds=10))
    session_id = str(uuid4())
    header = {"type": "session", "version": 3, "id": session_id, "cwd": str(cwd)}
    log = directory / f"2026-10-05_{session_id}.jsonl"
    log.write_text(json.dumps(header) + "\n")
    marker = directory / f".deck-native-{pane_pid}-{pane_start}.json"
    value = {
        "version": 1, "pane": {"pid": pane_pid, "start": pane_start},
        "native": {"pid": native_pid, "start": native_start}, "cwd": str(cwd),
        "session_id": session_id, "session_file": str(log), "session_header": header,
        "session_persisted": True, "state": "working", "reason": "native_turn_started",
        "observed_at": (now - timedelta(seconds=1)).isoformat(),
    }

    def write():
        marker.write_text(json.dumps(value))

    def observe(provider="pi-cli", candidates=None):
        return activity._observe(2, provider, None, candidates if candidates is not None else [
            activity.ActivityBinding(pane_pid, pane_start, str(cwd), native_pid,
                                     now - timedelta(seconds=5))], False, now)

    write()
    return {
        "value": value, "write": write, "observe": observe, "process": process,
        "marker": marker, "log": log, "cwd": cwd, "proc": proc, "now": now,
        "pane_pid": pane_pid, "native_pid": native_pid, "pane_start": pane_start,
        "native_start": native_start, "directory": directory,
    }


@pytest.mark.parametrize("scenarios", [
    pytest.param((('working', 'native_turn_started'), ('working', 'native_progress')), id="working"),
    pytest.param((('idle', 'native_turn_completed'), ('idle', 'native_turn_interrupted')), id="settled_or_interrupted"),
    pytest.param((('idle', 'native_input_requested'),), id="input_requested"),
    pytest.param((('unknown', 'no_native_event'), ('unknown', 'native_session_ended')), id="unknown"),
])
def test_pi_native_boundaries(isolated_case, scenarios):
    for state, reason in scenarios:
        with isolated_case(_make_native) as (native, _):
            native["value"].update(state=state, reason=reason)
            native["write"]()
            result = native["observe"]()
            assert (result.state, result.reason) == (state, reason)
            assert result.observed_at is not None


@pytest.mark.invariant
def test_pi_first_pending_turn_uses_exact_sdk_header(native):
    native["log"].unlink()
    native["value"]["session_persisted"] = False
    native["write"]()
    result = native["observe"]()
    assert result.state == "working"
    assert set(result.model_dump()) == {"slot_id", "state", "reason", "observed_at", "waiting_input"}
    assert str(native["cwd"]) not in result.model_dump_json()


@pytest.mark.invariant
def test_pi_missing_persisted_log_is_unknown(native):
    native["log"].unlink()
    assert native["observe"]().state == "unknown"


def test_pi_uses_marker_instead_of_newest_file(native):
    other = dict(native["value"]["session_header"], id=str(uuid4()))
    (native["directory"] / "2099-newest.jsonl").write_text(json.dumps(other) + "\n")
    assert native["observe"]().state == "working"


@pytest.mark.invariant
@pytest.mark.parametrize("scenarios", [
    pytest.param(('pane', 'native', 'cwd', 'session_id', 'session_file', 'session_header'), id="missing_binding"),
    pytest.param(('state', 'reason', 'observed_at', 'session_persisted'), id="missing_observation"),
])
def test_pi_missing_fields_fail_closed(isolated_case, scenarios):
    for field in scenarios:
        with isolated_case(_make_native) as (native, _):
            del native["value"][field]
            native["write"]()
            assert native["observe"]().state == "unknown"


@pytest.mark.invariant
@pytest.mark.parametrize("scenarios", [
    pytest.param((('version', True), ('version', 2)), id="version"),
    pytest.param((
        ('pane', {'pid': 50000, 'start': 'different'}),
        ('native', {'pid': True, 'start': '1001'}),
        ('native', {'pid': 50010, 'start': '0'}),
        ('native', {'pid': 50010, 'start': 'reused'}),
    ), id="process_identity"),
    pytest.param((('session_id', 'partial'), ('session_file', 'relative.jsonl')), id="session_binding"),
    pytest.param((('state', 'approved'), ('state', 'stopped'), ('reason', 'private prompt')), id="state_or_reason"),
    pytest.param((('session_persisted', 'false'),), id="persistence_type"),
])
def test_pi_invalid_metadata_fails_closed(isolated_case, scenarios):
    for field, value in scenarios:
        with isolated_case(_make_native) as (native, _):
            native["value"][field] = value
            native["write"]()
            assert native["observe"]().state == "unknown"


@pytest.mark.invariant
def test_pi_expired_observation_does_not_infer_activity(native):
    native["value"].update(observed_at=(native["now"] - timedelta(seconds=181)).isoformat())
    # A long-lived process can have an old, otherwise valid native event.
    native_start = native["now"] - timedelta(seconds=300)
    native["write"]()
    result = pi.observe_pi(native["pane_pid"], native["pane_start"], str(native["cwd"]),
                           native["now"], native_start, native["native_pid"], native["native_start"])
    assert (result[0], result[1]) == ("unknown", "native_event_stale")


@pytest.mark.invariant
def test_pi_old_or_future_native_event_is_unknown(isolated_case):
    for offset in (-11, 6):
        with isolated_case(_make_native) as (native, _):
            native["value"]["observed_at"] = (native["now"] + timedelta(seconds=offset)).isoformat()
            native["write"]()
            assert native["observe"]().state == "unknown"


@pytest.mark.invariant
def test_pi_naive_time_is_unknown(native):
    native["value"]["observed_at"] = native["now"].replace(tzinfo=None).isoformat()
    native["write"]()
    assert native["observe"]().state == "unknown"


@pytest.mark.invariant
@pytest.mark.parametrize("scenarios", [
    pytest.param(("", "{"), id="unreadable_record"),
    pytest.param(("null", "[]"), id="non_object"),
    pytest.param(('x' * 16385,), id="read_limit"),
])
def test_pi_partial_malformed_or_excessive_marker_is_unknown(isolated_case, scenarios):
    for content in scenarios:
        with isolated_case(_make_native) as (native, _):
            native["marker"].write_text(content)
            assert native["observe"]().state == "unknown"


@pytest.mark.invariant
def test_pi_foreign_file_header_is_unknown(isolated_case):
    for field in ('id', 'cwd', 'version', 'type'):
        with isolated_case(_make_native) as (native, _):
            header = dict(native["value"]["session_header"], **{field: "foreign"})
            native["log"].write_text(json.dumps(header) + "\n")
            assert native["observe"]().state == "unknown"


@pytest.mark.invariant
def test_pi_unreadable_marker_is_unknown(native, monkeypatch):
    monkeypatch.setattr(pi, "_read", lambda *args, **kwargs: (_ for _ in ()).throw(PermissionError()))
    assert native["observe"]().state == "unknown"


@pytest.mark.invariant
def test_pi_cross_user_cwd_access_uses_authenticated_project_and_headers(native, monkeypatch):
    from pathlib import Path
    original = Path.resolve
    restricted = native["proc"] / str(native["native_pid"]) / "cwd"
    def resolve(path, *args, **kwargs):
        if path == restricted:
            raise PermissionError()
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "resolve", resolve)
    assert native["observe"]().state == "working"
    native["value"]["session_header"]["cwd"] = "/foreign"
    native["write"]()
    assert native["observe"]().state == "unknown"


@pytest.mark.invariant
def test_pi_symlink_is_unknown(isolated_case):
    for target in ('marker', 'log'):
        with isolated_case(_make_native) as (native, _):
            path = native[target]
            moved = path.with_suffix(".old")
            path.rename(moved)
            path.symlink_to(moved)
            assert native["observe"]().state == "unknown"


@pytest.mark.invariant
def test_pi_world_writable_marker_is_unknown(native):
    native["marker"].chmod(0o666)
    assert native["observe"]().state == "unknown"


@pytest.mark.invariant
def test_pi_pid_reuse_cannot_supply_working(isolated_case):
    for identity in ('pane', 'native'):
        with isolated_case(_make_native) as (native, _):
            pid = native[f"{identity}_pid"]
            native["process"](pid, 1 if identity == "pane" else native["pane_pid"], "9999")
            assert native["observe"]().state != "working"


@pytest.mark.invariant
def test_pi_unrelated_native_process_is_unknown(native):
    native["process"](native["native_pid"], 1, native["native_start"])
    assert native["observe"]().state == "unknown"


@pytest.mark.invariant
def test_pi_wrong_executable_is_unknown(native):
    native["process"](native["native_pid"], native["pane_pid"], native["native_start"], command=b"python\0")
    assert native["observe"]().state == "unknown"


@pytest.mark.invariant
def test_pi_stopped_native_process_is_static(isolated_case):
    for state in ('T', 'Z'):
        with isolated_case(_make_native) as (native, _):
            native["process"](native["native_pid"], native["pane_pid"], native["native_start"], state=state)
            assert native["observe"]().state == "stopped"


@pytest.mark.invariant
def test_pi_marker_changed_during_observation_is_unknown(native, monkeypatch):
    original = pi._read
    reads = 0
    def changed(path, *args, **kwargs):
        nonlocal reads
        if path == native["marker"]:
            reads += 1
            if reads == 2:
                return b'{}'
        return original(path, *args, **kwargs)
    monkeypatch.setattr(pi, "_read", changed)
    result = native["observe"]()
    assert (result.state, result.reason) == ("unknown", "binding_changed")


@pytest.mark.invariant
def test_no_binding_or_unsupported_provider_stays_unknown(native):
    assert native["observe"](candidates=[]).state == "unknown"
    assert native["observe"](provider="claude-code").reason == "session_identity_unavailable"


@pytest.mark.invariant
def test_codex_still_requires_explicit_session_identity(native):
    assert native["observe"](provider="codex-cli").reason == "session_identity_unavailable"


@pytest.mark.parametrize("scenarios", [
    pytest.param((('task_started', 'working'),), id="working"),
    pytest.param((('task_complete', 'idle'), ('turn_aborted', 'idle'), ('error', 'idle')), id="idle"),
    pytest.param((('token_count', 'unknown'),), id="unknown"),
])
def test_codex_native_parser_is_preserved(isolated_case, scenarios):
    for event, expected in scenarios:
        with isolated_case(_make_native) as (native, _):
            session_id = str(uuid4())
            native["log"].write_text(json.dumps({"type": "session_meta", "payload": {
                "id": session_id, "cwd": str(native["cwd"])}}) + "\n" + json.dumps({
                "type": "event_msg", "payload": {"type": event},
                "timestamp": (native["now"] - timedelta(seconds=1)).isoformat()}) + "\n")
            result = activity._native_state(native["log"], session_id, str(native["cwd"]),
                                            native["now"], native["now"] - timedelta(seconds=10))
            assert result[0] == expected


@pytest.mark.invariant
def test_codex_usage_limit_survives_turn_cleanup_until_a_new_turn(isolated_case):
    for event in ('error', 'task_complete'):
        with isolated_case(_make_native) as (native, _):
            now = native["now"]
            session_id = str(uuid4())
            error = {"codex_error_info": "usage_limit_exceeded"}
            payload = {"type": event, **(error if event == "error" else {"error": error})}
            rows = [
                {"type": "session_meta", "payload": {"id": session_id, "cwd": str(native["cwd"])}},
                {"type": "event_msg", "payload": payload, "timestamp": (now - timedelta(seconds=5)).isoformat()},
                {"type": "event_msg", "payload": {"type": "task_complete"},
                 "timestamp": (now - timedelta(seconds=4)).isoformat()},
            ]
            path = native["log"]
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            args = (path, session_id, str(native["cwd"]), now, now - timedelta(seconds=10))
            state, reason, at = activity._native_state(*args)
            assert (state, reason, at) == ("unknown", activity.PROVIDER_USAGE_LIMIT, now - timedelta(seconds=5))
            wake_at = now.replace(tzinfo=None)
            assert not wake_followup_service._known_idle_before(SimpleNamespace(activity_state=state, idle_since=at), wake_at)
            with path.open("a") as stream:
                stream.write(json.dumps({"type": "event_msg", "payload": {"type": "task_started"},
                                         "timestamp": (now - timedelta(seconds=3)).isoformat()}) + "\n")
            assert activity._native_state(*args)[:2] == ("working", "native_turn_started")
            with path.open("a") as stream:
                stream.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete"},
                                         "timestamp": (now - timedelta(seconds=2)).isoformat()}) + "\n")
            state, reason, at = activity._native_state(*args)
            assert reason == "native_turn_completed"
            assert wake_followup_service._known_idle_before(SimpleNamespace(activity_state=state, idle_since=at), wake_at)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("scenarios", [
    pytest.param((None,), id="current"),
    pytest.param(('closed', 'retired'), id="inactive"),
    pytest.param(('no_capability', 'observed'), id="unauthenticated"),
    pytest.param(('provider', 'old_member'), id="wrong_identity"),
])
async def test_pi_inputs_require_current_authenticated_live_mail_binding(isolated_case, scenarios):
    for invalid in scenarios:
        with isolated_case(_make_native) as (native, _):
            async with _database() as db:
                preset = AgentTeamPreset(name="Fixture")
                db.add(preset)
                await db.flush()
                slot = AgentTeamSlot(preset_id=preset.id, display_name="Worker", provider="pi-cli",
                    repo_id="fixture", repo_path=str(native["cwd"]), repo_name="fixture")
                db.add(slot)
                await db.flush()
                member = MailTeamMember(identity_key="fixture-member", repo_id="fixture",
                    repo_path=str(native["cwd"]), repo_name="fixture", display_name="Worker",
                    team_preset_id=preset.id, team_slot_id=slot.id)
                db.add(member)
                await db.flush()
                session = MailAgentSession(member_id=member.id, provider="pi-cli", source="mcp",
                    session_key="fixture", cwd=str(native["cwd"]), team_preset_id=preset.id,
                    team_slot_id=slot.id, capability_token_hash="fixture-only", mailbox_status="connected",
                    pid=native["native_pid"], created_at=(native["now"] - timedelta(seconds=5)).replace(tzinfo=None),
                    bound_pane_pid=native["pane_pid"], bound_pane_proc_start=native["pane_start"])
                db.add(session)
                db.add(AgentPaneBinding(pane_pid=native["pane_pid"], pane_proc_start=native["pane_start"],
                    slot_id=slot.id, preset_id=preset.id))
                if invalid == "closed":
                    session.closed_at = datetime.utcnow()
                elif invalid == "no_capability":
                    session.capability_token_hash = None
                elif invalid == "observed":
                    session.source = "observed"
                elif invalid == "retired":
                    db.add(MailPaneLifecycle(pane_pid=native["pane_pid"], pane_proc_start=native["pane_start"],
                        retired_at=datetime.utcnow()))
                elif invalid == "provider":
                    session.provider = "codex-cli"
                elif invalid == "old_member":
                    db.add(MailTeamMember(identity_key="replacement", repo_id="fixture", repo_path=str(native["cwd"]),
                        repo_name="fixture", display_name="Replacement", team_preset_id=preset.id,
                        team_slot_id=slot.id, updated_at=datetime.utcnow() + timedelta(seconds=1)))
                await db.commit()
                entries = await activity._team_inputs(db, preset.id)
                assert len(entries) == 1
                assert bool(entries[0][3]) is (invalid is None)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_team_binding_is_checked_after_native_observation(native, monkeypatch):
    entries = [(2, "pi-cli", None, [activity.ActivityBinding(native["pane_pid"], native["pane_start"],
        str(native["cwd"]), native["native_pid"], native["now"] - timedelta(seconds=5))], False)]
    calls = 0
    async def inputs(db, preset):
        nonlocal calls
        calls += 1
        return entries if calls == 1 else []
    monkeypatch.setattr(activity, "_team_inputs", inputs)
    result = await activity.observe_team(None, 1, include_agent_status=False)
    assert result.slots[0].state == "unknown"
    assert result.slots[0].reason == "binding_changed"
    assert result.slots[0].observed_at is None


@pytest.mark.invariant
def test_pi_refused_sibling_cannot_supply_current_owners_activity(native):
    sibling_pid = 50020
    native["process"](sibling_pid, native["pane_pid"], "1002")
    native["value"]["native"] = {"pid": sibling_pid, "start": "1002"}
    native["write"]()
    result = native["observe"]()
    assert (result.state, result.reason) == ("unknown", "native_identity_mismatch")


@pytest.mark.invariant
def test_pi_dead_auxiliary_session_does_not_hide_live_owner(native):
    owner = activity.ActivityBinding(native["pane_pid"], native["pane_start"], str(native["cwd"]),
        native["native_pid"], native["now"] - timedelta(seconds=5))
    dead = activity.ActivityBinding(native["pane_pid"], native["pane_start"], "/fixture-other-cwd",
        99999, native["now"] - timedelta(seconds=5))
    assert native["observe"](candidates=[owner, dead]).state == "working"


@pytest.mark.invariant
def test_pi_multiple_live_authenticated_native_processes_remain_unknown(native):
    sibling_pid = 50020
    native["process"](sibling_pid, native["pane_pid"], "1002")
    candidates = [activity.ActivityBinding(native["pane_pid"], native["pane_start"], str(native["cwd"]),
        pid, native["now"] - timedelta(seconds=5)) for pid in (native["native_pid"], sibling_pid)]
    assert native["observe"](candidates=candidates).reason == "ambiguous_binding"


@pytest.mark.invariant
def test_pi_reused_native_pid_after_registration_is_rejected(native, monkeypatch):
    monkeypatch.setattr(activity, "_process_started_at", lambda start: native["now"])
    assert native["observe"]().state != "working"


@pytest.mark.invariant
def test_pi_missing_authenticated_native_identity_is_unknown(native):
    binding = activity.ActivityBinding(native["pane_pid"], native["pane_start"], str(native["cwd"]))
    assert native["observe"](candidates=[binding]).reason == "native_identity_unavailable"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("scenarios", [
    pytest.param((None, 'ui_prompt_end'), id="unattested"),
    pytest.param(('agent_settled',), id="sdk_settlement"),
])
async def test_private_pi_settlement_requires_explicit_sdk_provenance(isolated_case, scenarios):
    for source in scenarios:
        with isolated_case(_make_native) as (native, monkeypatch):
            event_id = str(uuid4())
            native["value"].update(state="idle", reason="native_turn_completed", event_id=event_id)
            if source:
                native["value"]["event_source"] = source
            native["write"]()
            entries = [(2, "pi-cli", None, [activity.ActivityBinding(native["pane_pid"], native["pane_start"],
                str(native["cwd"]), native["native_pid"], native["now"] - timedelta(seconds=5))], False)]
            from unittest.mock import AsyncMock
            monkeypatch.setattr(activity, "_team_inputs", AsyncMock(return_value=entries))
            private = (await activity.observe_private_team(None, 1))[2]
            assert private.identity and private.state == "idle"
            assert private.settlement_id == (event_id if source == "agent_settled" else None)
            assert "event_id" not in native["observe"]().model_dump()


@pytest.mark.invariant
def test_codex_settlement_cursor_contains_no_reply_or_tool_data(native):
    session_id = str(uuid4())
    timestamp = (native["now"] - timedelta(seconds=1)).isoformat()
    native["log"].write_text(json.dumps({"type": "session_meta", "payload": {
        "id": session_id, "cwd": str(native["cwd"])}}) + "\n" + json.dumps({
        "type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "Private fixture reply"},
        "timestamp": timestamp}) + "\n")
    metadata = {}
    result = activity._native_state(native["log"], session_id, str(native["cwd"]),
        native["now"], native["now"] - timedelta(seconds=10), provenance=metadata)
    assert result[1] == "native_turn_completed" and metadata["event_source"] == "task_complete"
    assert len(metadata["event_id"]) == 64
    assert "Private fixture reply" not in json.dumps(metadata)


@pytest.mark.invariant
def test_stale_codex_turn_retains_private_identity_without_activity_or_settlement(native):
    session_id = str(uuid4())
    native["log"].write_text(json.dumps({"type": "session_meta", "payload": {
        "id": session_id, "cwd": str(native["cwd"])}}) + "\n" + json.dumps({
        "type": "event_msg", "payload": {"type": "task_started"},
        "timestamp": (native["now"] - timedelta(seconds=181)).isoformat()}) + "\n")
    metadata = {}
    result = activity._native_state(native["log"], session_id, str(native["cwd"]),
        native["now"], native["now"] - timedelta(seconds=300), provenance=metadata)
    assert result[:2] == ("unknown", "native_event_stale")
    assert metadata["session_id"] == session_id and len(metadata["event_id"]) == 64
    assert "event_source" not in metadata and "current_settlement_id" not in metadata


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_stale_pi_event_retains_private_identity_without_settlement(isolated_case):
    scenarios = (
        ('working', 'native_turn_started', 'agent_start'),
        ('idle', 'native_turn_completed', 'agent_settled'),
    )
    for state, reason, source in scenarios:
        with isolated_case(_make_native) as (native, monkeypatch):
            from unittest.mock import AsyncMock
            event_id = str(uuid4())
            native["value"].update(state=state, reason=reason, event_id=event_id, event_source=source,
                observed_at=(native["now"] - timedelta(seconds=181)).isoformat())
            native["write"]()
            monkeypatch.setattr(activity, "_process_started_at", lambda _: native["now"] - timedelta(seconds=300))
            entries = [(2, "pi-cli", None, [activity.ActivityBinding(native["pane_pid"], native["pane_start"],
                str(native["cwd"]), native["native_pid"], native["now"] - timedelta(seconds=250))], False)]
            monkeypatch.setattr(activity, "_team_inputs", AsyncMock(return_value=entries))
            private = (await activity.observe_private_team(None, 1))[2]
            assert private.identity and private.cursor == event_id
            assert (private.state, private.reason) == ("unknown", "native_event_stale")
            assert private.settlement_id is None and private.current_settlement_id is None


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("scenarios", [
    pytest.param(('fresh',), id="fresh_sdk_attestation"),
    pytest.param(('expired', 'future', 'before_event', 'heartbeat'), id="unusable_attestation"),
])
async def test_sdk_idle_attestation_keeps_old_debt_current_without_creating_new_event(isolated_case, scenarios):
    for attestation in scenarios:
        with isolated_case(_make_native) as (native, monkeypatch):
            from unittest.mock import AsyncMock
            event_id = str(uuid4())
            native["value"].update(state="idle", reason="native_turn_completed", event_id=event_id,
                event_source="agent_settled", observed_at=(native["now"] - timedelta(seconds=600)).isoformat(),
                attested_at=native["now"].isoformat(), attestation_source="sdk_idle")
            if attestation == "expired": native["value"]["attested_at"] = (native["now"] - timedelta(seconds=31)).isoformat()
            elif attestation == "future": native["value"]["attested_at"] = (native["now"] + timedelta(seconds=10)).isoformat()
            elif attestation == "before_event": native["value"]["attested_at"] = (native["now"] - timedelta(seconds=601)).isoformat()
            elif attestation == "heartbeat": native["value"]["attestation_source"] = "mail_heartbeat"
            native["write"]()
            monkeypatch.setattr(activity, "_process_started_at", lambda _: native["now"] - timedelta(seconds=700))
            entries = [(2, "pi-cli", None, [activity.ActivityBinding(native["pane_pid"], native["pane_start"],
                str(native["cwd"]), native["native_pid"], native["now"] - timedelta(seconds=650))], False)]
            monkeypatch.setattr(activity, "_team_inputs", AsyncMock(return_value=entries))
            private = (await activity.observe_private_team(None, 1))[2]
            assert private.settlement_id is None  # An old event cannot create a new trigger.
            assert private.current_settlement_id == (event_id if attestation == "fresh" else None)
            assert private.state == ("idle" if attestation == "fresh" else "unknown")


@pytest.fixture
def codex_first_launch(tmp_path, monkeypatch):
    return _make_codex_first_launch(tmp_path, monkeypatch)


def _make_codex_first_launch(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    process = proc / "50"
    (process / "fd").mkdir(parents=True)
    (process / "cmdline").write_bytes(b"codex\0--no-alt-screen\0")
    home = tmp_path / "codex"
    (home / "sessions").mkdir(parents=True)
    cwd = tmp_path / "repo"
    cwd.mkdir()
    now = datetime.now(timezone.utc)
    session_id = str(uuid4())
    path = home / "sessions" / f"rollout-fixture-{session_id}.jsonl"
    header = {"type": "session_meta", "timestamp": (now - timedelta(seconds=4)).isoformat(),
              "payload": {"id": session_id, "cwd": str(cwd)}}
    turn = {"type": "event_msg", "timestamp": (now - timedelta(seconds=2)).isoformat(),
            "payload": {"type": "task_started"}}
    path.write_text("".join(json.dumps(row) + "\n" for row in (header, turn)))
    (process / "fd" / "3").symlink_to(path)
    monkeypatch.setattr(activity, "_PROC", proc, raising=False)
    monkeypatch.setattr(activity, "_codex_home", lambda pid: home)
    monkeypatch.setattr(activity, "_process", lambda pid: ("S", "1000"))
    monkeypatch.setattr(activity, "_process_started_at", lambda start: now - timedelta(seconds=10))
    binding = activity.ActivityBinding(50, "1000", str(cwd))
    return locals()


def test_codex_first_launch_captures_identity_before_attributing_activity(codex_first_launch):
    f = codex_first_launch
    provenance = {}
    observed = activity._observe(2, "codex-cli", None, [f["binding"]], False, f["now"], provenance=provenance)
    assert (observed.state, observed.reason) == ("unknown", "session_identity_unavailable")
    assert provenance["discovered_session_id"] == f["session_id"]
    assert "event_id" not in provenance
    assert f["session_id"] not in observed.model_dump_json()


@pytest.mark.invariant
def test_codex_first_launch_rejects_process_replaced_during_discovery(codex_first_launch, monkeypatch):
    f = codex_first_launch
    find_rollout = activity._new_codex_rollout

    def replace_process_after_discovery(*args, **kwargs):
        rollout = find_rollout(*args, **kwargs)
        assert rollout is not None and rollout.session_id == f["session_id"]
        monkeypatch.setattr(activity, "_process", lambda pid: ("S", "2000"))
        return rollout

    monkeypatch.setattr(activity, "_new_codex_rollout", replace_process_after_discovery)
    provenance = {}
    observed = activity._observe(2, "codex-cli", None, [f["binding"]], False, f["now"], provenance=provenance)
    assert (observed.state, observed.reason) == ("unknown", "binding_changed")
    assert "discovered_session_id" not in provenance


@pytest.mark.invariant
@pytest.mark.parametrize("scenarios", [
    pytest.param(('cwd', 'uuid', 'ambiguous'), id="mismatched_or_ambiguous_rollout"),
    pytest.param(('old', 'future'), id="timestamp_outside_window"),
    pytest.param(('world_write',), id="unsafe_file_permissions"),
])
def test_codex_rollout_capture_refuses_invalid_evidence(isolated_case, scenarios):
    for invalid in scenarios:
        with isolated_case(_make_codex_first_launch) as (codex_first_launch, _):
            f = codex_first_launch
            header = f["header"]
            if invalid == "cwd":
                header["payload"]["cwd"] = "/other"
            elif invalid == "old":
                header["timestamp"] = (f["now"] - timedelta(seconds=100)).isoformat()
            elif invalid == "future":
                header["timestamp"] = (f["now"] + timedelta(seconds=100)).isoformat()
            elif invalid == "uuid":
                header["payload"]["id"] = str(uuid4())
            elif invalid == "world_write":
                f["path"].chmod(0o666)
            else:
                other = f["home"] / "sessions" / f"rollout-fixture-{uuid4()}.jsonl"
                other_header = dict(header, payload={"id": other.stem[-36:], "cwd": str(f["cwd"])})
                other.write_text(json.dumps(other_header) + "\n")
                (f["process"] / "fd" / "4").symlink_to(other)
            f["path"].write_text(json.dumps(header) + "\n")
            provenance = {}
            observed = activity._observe(2, "codex-cli", None, [f["binding"]], False, f["now"], provenance=provenance)
            assert observed.state == "unknown"
            assert "discovered_session_id" not in provenance


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_codex_first_launch_is_observed_after_saving_its_resume_id(db, codex_first_launch):
    launch_options = None
    f = codex_first_launch
    preset = AgentTeamPreset(name="Codex fixture")
    db.add(preset)
    await db.flush()
    slot = AgentTeamSlot(preset_id=preset.id, display_name="Worker", provider="codex-cli",
                         repo_id="fixture", repo_name="fixture", repo_path=str(f["cwd"]),
                         launch_mode="plain", launch_options=launch_options)
    db.add(slot)
    await db.flush()
    member = MailTeamMember(identity_key="codex-first-launch-fixture", repo_id="fixture",
        repo_path=str(f["cwd"]), repo_name="fixture", display_name="Worker",
        team_preset_id=preset.id, team_slot_id=slot.id)
    db.add(member)
    await db.flush()
    db.add(MailAgentSession(member_id=member.id, provider="codex-cli", source="mcp",
        session_key="codex-first-launch", cwd=str(f["cwd"]), team_preset_id=preset.id,
        team_slot_id=slot.id, capability_token_hash="fixture-only", mailbox_status="connected",
        bound_pane_pid=f["binding"].pane_pid, bound_pane_proc_start=f["binding"].pane_start))
    db.add(AgentPaneBinding(pane_pid=f["binding"].pane_pid, pane_proc_start=f["binding"].pane_start,
        slot_id=slot.id, preset_id=preset.id))
    await db.commit()
    result = await activity.observe_team(db, preset.id)
    await db.refresh(slot)
    assert result.slots[0].state == "unknown"
    assert f["session_id"] not in result.model_dump_json()
    assert slot.launch_options["session_id"] == f["session_id"]
    assert slot.launch_mode == "resume"

    next_result = await activity.observe_team(db, preset.id)
    assert (next_result.slots[0].state, next_result.slots[0].reason) == ("working", "native_turn_started")
    assert f["session_id"] not in next_result.model_dump_json()
    assert (f["process"] / "cmdline").read_bytes() == b"codex\0--no-alt-screen\0"
    private = (await activity.observe_private_team(db, preset.id))[slot.id]
    assert private.state == "working"
    assert private.identity and private.binding_identity and private.cursor
    assert private.settlement_id is None


@pytest.mark.invariant
def test_codex_refuses_to_observe_an_incorrect_resume_selector(codex_first_launch):
    f = codex_first_launch
    (f["process"] / "cmdline").write_bytes(b"codex\0resume\0" + str(uuid4()).encode() + b"\0")
    provenance = {}
    observed = activity._observe(2, "codex-cli", f["session_id"], [f["binding"]], False,
                                 f["now"], provenance=provenance)
    assert observed.state == "unknown"
    assert "pane_pid" not in provenance and "event_id" not in provenance


@pytest.mark.invariant
@pytest.mark.parametrize("scenarios", [
    pytest.param(('after_capture', 'after_read'), id="descriptor_changed"),
    pytest.param(('argv',), id="command_changed"),
])
def test_codex_first_launch_refuses_changed_rollout_evidence(isolated_case, scenarios):
    for replace_when in scenarios:
        with isolated_case(_make_codex_first_launch) as (codex_first_launch, monkeypatch):
            f = codex_first_launch
            target = f["process"] / "fd" / "3"
            original = activity._native_state

            def replace_rollout(path, *args, **kwargs):
                if replace_when == "argv":
                    result = original(path, *args, **kwargs)
                    (f["process"] / "cmdline").write_bytes(b"other\0")
                    return result
                content = path.read_bytes()
                other = path.with_name("other-rollout")
                target.unlink()
                if replace_when == "after_capture":
                    path.rename(other)
                    target.symlink_to(other)
                    path.write_bytes(content)
                    return original(path, *args, **kwargs)
                result = original(path, *args, **kwargs)
                other.write_bytes(content)
                target.symlink_to(other)
                return result

            monkeypatch.setattr(activity, "_native_state", replace_rollout)
            provenance = {}
            observed = activity._observe(2, "codex-cli", f["session_id"], [f["binding"]], False,
                                         f["now"], provenance=provenance)
            reason = "binding_changed" if replace_when == "argv" else "native_log_unavailable"
            assert (observed.state, observed.reason) == ("unknown", reason)
            assert "pane_pid" not in provenance and "event_id" not in provenance


@pytest.mark.invariant
def test_codex_capture_refuses_replaced_descriptor_file(codex_first_launch, monkeypatch):
    import os
    f = codex_first_launch
    replacement = f["home"] / "sessions" / "replacement"
    replacement.write_bytes(f["path"].read_bytes())
    actual_stat = os.stat
    def mismatch(path, *args, **kwargs):
        if str(path) == str(f["process"] / "fd" / "3"):
            return actual_stat(replacement)
        return actual_stat(path, *args, **kwargs)
    monkeypatch.setattr(activity.os, "stat", mismatch)
    provenance = {}
    activity._observe(2, "codex-cli", None, [f["binding"]], False, f["now"], provenance=provenance)
    assert "discovered_session_id" not in provenance


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["binding", "duplicate", "mode", "options"])
async def test_codex_capture_does_not_replace_changed_or_duplicate_slot(db, codex_first_launch, monkeypatch, invalid):
    from unittest.mock import AsyncMock
    f = codex_first_launch
    preset = AgentTeamPreset(name="Codex safety fixture")
    db.add(preset)
    await db.flush()
    slot = AgentTeamSlot(preset_id=preset.id, display_name="Worker", provider="codex-cli",
                         repo_id="fixture", repo_name="fixture", repo_path=str(f["cwd"]),
                         launch_mode="plain", launch_options={})
    db.add(slot)
    await db.commit()
    entry = (slot.id, "codex-cli", None, [f["binding"]], False)
    if invalid == "duplicate":
        db.add(AgentTeamSlot(preset_id=preset.id, display_name="Other", provider="claude-code",
                            repo_id="fixture", repo_name="fixture", repo_path=str(f["cwd"]),
                            launch_options={"session_id": f["session_id"]}))
        await db.commit()
    elif invalid == "mode":
        slot.launch_mode = "resume"
        await db.commit()
    elif invalid == "options":  # #3202: another writer saves options after this slot was read
        await db.refresh(slot)
        await db.execute(update(AgentTeamSlot).where(AgentTeamSlot.id == slot.id).values(
            launch_options={"model": "other"}).execution_options(synchronize_session=False))
    values = AsyncMock(side_effect=[[entry], []]) if invalid == "binding" else AsyncMock(return_value=[entry])
    monkeypatch.setattr(activity, "_team_inputs", values)
    result = await activity.observe_team(db, preset.id)
    await db.refresh(slot)
    assert "session_id" not in slot.launch_options
    assert result.slots[0].state == "unknown"


def _codex_long_turn(native, session_id, *, start_age, filler_bytes, progress_age=1,
                     progress_event="token_count", completed=False):
    """A Codex turn whose task_started is followed by filler_bytes of tool records (#1201)."""
    now = native["now"]
    at = lambda age: (now - timedelta(seconds=age)).isoformat()
    rows = [{"type": "session_meta", "payload": {"id": session_id, "cwd": str(native["cwd"])}},
            {"type": "event_msg", "payload": {"type": "task_started"}, "timestamp": at(start_age)}]
    chunk = "x" * 1000
    for _ in range(filler_bytes // 1000 + 1):
        rows.append({"type": "response_item", "payload": {"type": "custom_tool_call_output", "output": chunk},
                     "timestamp": at(start_age)})
    if progress_event:
        rows.append({"type": "event_msg", "payload": {"type": progress_event}, "timestamp": at(progress_age)})
    if completed:
        rows.append({"type": "event_msg", "payload": {"type": "task_complete"}, "timestamp": at(progress_age)})
    native["log"].write_text("".join(json.dumps(row) + "\n" for row in rows))


def test_codex_long_turn_keeps_its_start_beyond_the_tail(native, monkeypatch):
    # #1201: a long turn pushed task_started out of the tail, so a working member read "unknown".
    monkeypatch.setattr(activity, "_TAIL_BYTES", 4096)
    session_id = str(uuid4())
    _codex_long_turn(native, session_id, start_age=60, filler_bytes=3 * 4096)
    assert native["log"].stat().st_size > 3 * 4096
    result = activity._native_state(native["log"], session_id, str(native["cwd"]),
                                    native["now"], native["now"] - timedelta(seconds=120))
    assert result[:2] == ("working", "native_turn_started")


@pytest.mark.invariant
def test_codex_lookback_never_uses_a_start_from_before_the_process(native, monkeypatch):
    monkeypatch.setattr(activity, "_TAIL_BYTES", 4096)
    session_id = str(uuid4())
    _codex_long_turn(native, session_id, start_age=600, filler_bytes=3 * 4096)
    result = activity._native_state(native["log"], session_id, str(native["cwd"]),
                                    native["now"], native["now"] - timedelta(seconds=120))
    assert result[0] == "unknown"


def test_codex_lookback_recovers_fresh_progress_beyond_its_boundary(isolated_case):
    for progress_event in ('token_count', 'item_completed'):
        with isolated_case(_make_native) as (native, monkeypatch):
            monkeypatch.setattr(activity, "_TAIL_BYTES", 4096)
            monkeypatch.setattr(activity, "_MAX_HISTORY_BYTES", 8192)
            session_id = str(uuid4())
            _codex_long_turn(native, session_id, start_age=3600, filler_bytes=4 * 4096, progress_event=progress_event)
            assert native["log"].stat().st_size > activity._MAX_HISTORY_BYTES
            metadata = {}
            result = activity._native_state(native["log"], session_id, str(native["cwd"]),
                                            native["now"], native["now"] - timedelta(hours=2), provenance=metadata)
            assert result == ("working", "native_turn_in_progress_long", native["now"] - timedelta(seconds=1))
            assert metadata["event_id"] and "event_source" not in metadata


@pytest.mark.invariant
@pytest.mark.parametrize("progress_event,progress_age,process_age,reason", [
    ("token_count", 181, 7200, "native_event_stale"),
    ("item_completed", 12, 5, "native_event_before_process"),
    ("token_count", -6, 7200, "observation_invalid"),
    (None, 1, 7200, "no_native_event"),
])
def test_codex_clipped_turn_without_current_progress_is_unknown(
    native, monkeypatch, progress_event, progress_age, process_age, reason,
):
    monkeypatch.setattr(activity, "_TAIL_BYTES", 4096)
    monkeypatch.setattr(activity, "_MAX_HISTORY_BYTES", 8192)
    session_id = str(uuid4())
    _codex_long_turn(native, session_id, start_age=3600, filler_bytes=4 * 4096,
                     progress_age=progress_age, progress_event=progress_event)
    state, actual_reason, _ = activity._native_state(native["log"], session_id, str(native["cwd"]),
        native["now"], native["now"] - timedelta(seconds=process_age))
    assert (state, actual_reason) == ("unknown", reason)


@pytest.mark.invariant
def test_codex_clipped_turn_rejects_an_incomplete_tail(native, monkeypatch):
    monkeypatch.setattr(activity, "_TAIL_BYTES", 4096)
    monkeypatch.setattr(activity, "_MAX_HISTORY_BYTES", 8192)
    session_id = str(uuid4())
    _codex_long_turn(native, session_id, start_age=3600, filler_bytes=4 * 4096)
    with native["log"].open("a") as stream:
        stream.write('{"type":')

    result = activity._native_state(native["log"], session_id, str(native["cwd"]),
                                    native["now"], native["now"] - timedelta(hours=2))
    assert result == ("unknown", "observation_incomplete", None)


def test_codex_long_turn_completion_beyond_the_tail_reads_idle(native, monkeypatch):
    # #1201 review: the same long turn, then a task_complete, settles as idle.
    monkeypatch.setattr(activity, "_TAIL_BYTES", 4096)
    monkeypatch.setattr(activity, "_MAX_HISTORY_BYTES", 8192)
    session_id = str(uuid4())
    _codex_long_turn(native, session_id, start_age=60, filler_bytes=3 * 4096, completed=True)
    with native["log"].open("a") as stream:
        stream.write(json.dumps({"type": "event_msg", "payload": {"type": "token_count"},
                                 "timestamp": native["now"].isoformat()}) + "\n")
    metadata = {}
    result = activity._native_state(native["log"], session_id, str(native["cwd"]),
                                    native["now"], native["now"] - timedelta(seconds=120), provenance=metadata)
    assert result[:2] == ("idle", "native_turn_completed")
    assert metadata["event_source"] == "task_complete"
