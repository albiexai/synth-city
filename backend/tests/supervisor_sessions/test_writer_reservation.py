"""#2374 (S5a-2): one writer at a time per Supervisor pane. Synthetic sessions and a fake pane hub; no tmux."""

import asyncio
from datetime import datetime, timedelta
import shutil
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import database
from app.models.database import (
    AgentTeamPreset, FactoryAuditEvent, FactoryUser, SupervisorSession, SupervisorWriterReservation as Reservation,
    TeamGithubScope,
)
from app.services import factory_audit_service as audit
from app.services.external_agent_mail_service import external_agent_mail_service
from app.services.supervisor_sessions import service, writer

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 12, 16, 1, 0, 0)
ACTOR = audit.derive_actor(actor_kind="operator")
_SCHEMA: list = []


async def _schema_copy(tmp_path_factory, tmp_path):
    """One schema build per run; every test gets its own copy of the empty database."""
    if not _SCHEMA:
        template = tmp_path_factory.mktemp("schema") / "writer.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{template}")
        async with engine.begin() as conn:
            await conn.run_sync(database.Base.metadata.create_all)
        await engine.dispose()
        _SCHEMA.append(template)
    target = tmp_path / "writer.db"
    shutil.copyfile(_SCHEMA[0], target)
    return target


@pytest_asyncio.fixture
async def env(tmp_path_factory, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{await _schema_copy(tmp_path_factory, tmp_path)}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as db:
        db.add_all([
            FactoryUser(id=1, display_name="Owner", role="member"),
            AgentTeamPreset(id=1, name="Served team"),
            TeamGithubScope(id=1, preset_id=1, repo_owner="example", repo_name="test", repo_path=str(tmp_path)),
        ])
        await db.flush()
        actor = await external_agent_mail_service.stage_owned_actor(db, owner_user_id=1)
        db.add(SupervisorSession(
            id=1, actor_id=actor.id, owner_user_id=1, preset_id=1, scope_id=1, provider="codex-cli", state="running",
            tmux_session=f"synth-supervisor-{actor.id}-1", pane_id="%7", pane_pid=4242, pane_proc_start="1234",
            boot_id="boot",
        ))
        second = await external_agent_mail_service.stage_owned_actor(db, owner_user_id=1)
        db.add(SupervisorSession(
            id=2, actor_id=second.id, owner_user_id=1, preset_id=1, scope_id=1, provider="codex-cli", state="running",
            tmux_session=f"synth-supervisor-{second.id}-2", pane_id="%8", pane_pid=4343, pane_proc_start="5678",
            boot_id="boot",
        ))
        await db.commit()
    sent: list[bytes] = []

    async def send(data: bytes) -> None:
        sent.append(data)

    yield SimpleNamespace(sessions=sessions, sent=sent, send=send)
    await engine.dispose()


async def take(env, ref, *, kind="terminal", at=T0, session_id=1):
    async with env.sessions() as db:
        return await writer.acquire(db, session_id=session_id, holder_kind=kind, holder_ref=ref, user_id=1, now=at,
                                    actor=ACTOR)


async def write(env, acquired, data, *, at, ref=None):
    async with env.sessions() as db:
        await writer.send_as_writer(db, acquired.reservation.id, holder_ref=ref or acquired.reservation.holder_ref,
                                    data=data, send=env.send, now=at)


async def rows(env):
    async with env.sessions() as db:
        return {row.holder_ref: (row.released_at is None, row.release_reason)
                for row in (await db.scalars(select(Reservation).order_by(Reservation.id))).all()}


async def test_one_live_writer_per_session(env):
    await take(env, "tab-a")
    with pytest.raises(writer.WriterBusy) as busy:
        await take(env, "paste-b", kind="paste", at=T0 + timedelta(seconds=5))
    assert (busy.value.status, busy.value.code, busy.value.holder) == (409, "supervisor_writer_busy", "the owner's terminal")
    assert await rows(env) == {"tab-a": (True, None)}


async def test_a_busy_refusal_leaves_no_open_transaction(env):
    first = await take(env, "tab-a")
    before = await rows(env)
    async with env.sessions() as refused:
        with pytest.raises(writer.WriterBusy):
            await writer.acquire(refused, session_id=1, holder_kind="paste", holder_ref="paste-b", user_id=1,
                                 now=T0 + timedelta(seconds=1), actor=ACTOR)
        assert not refused.in_transaction()
        # While the refused session is still open, the holder writes through another connection.
        await write(env, first, b"still writing", at=T0 + timedelta(seconds=2))
    async with env.sessions() as db:
        events = (await db.scalars(select(FactoryAuditEvent.event_kind).where(
            FactoryAuditEvent.event_kind.like("supervisor_writer.%")))).all()
    assert env.sent == [b"still writing"] and await rows(env) == before
    assert events == ["supervisor_writer.acquire"]


async def test_an_expired_writer_is_taken_over(env):
    await take(env, "tab-a")
    later = await take(env, "tab-b", at=T0 + timedelta(seconds=writer.WRITER_TIMEOUT_SECONDS + 1))
    assert later.displaced == ("tab-a",)
    assert await rows(env) == {"tab-a": (False, "timeout"), "tab-b": (True, None)}


async def test_old_holder_cannot_write_after_takeover(env):
    first = await take(env, "tab-a")
    second = await take(env, "tab-b", at=T0 + timedelta(seconds=writer.WRITER_TIMEOUT_SECONDS + 1))
    with pytest.raises(writer.WriterLost):
        await write(env, first, b"from a", at=T0 + timedelta(seconds=writer.WRITER_TIMEOUT_SECONDS + 2))
    await write(env, second, b"from b", at=T0 + timedelta(seconds=writer.WRITER_TIMEOUT_SECONDS + 2))
    assert env.sent == [b"from b"]


async def test_old_holder_cannot_write_after_release(env):
    first = await take(env, "tab-a")
    async with env.sessions() as db:
        await writer.release(db, first.reservation.id, holder_ref="tab-a", reason="detach", now=T0, actor=ACTOR)
    with pytest.raises(writer.WriterLost):
        await write(env, first, b"late", at=T0 + timedelta(seconds=1))
    assert env.sent == [] and await rows(env) == {"tab-a": (False, "detach")}


async def test_another_holder_cannot_release_the_writer(env):
    first = await take(env, "tab-a")
    async with env.sessions() as db:
        await writer.release(db, first.reservation.id, holder_ref="tab-b", reason="detach", now=T0, actor=ACTOR)
    await write(env, first, b"still mine", at=T0 + timedelta(seconds=1))
    assert env.sent == [b"still mine"] and await rows(env) == {"tab-a": (True, None)}


async def test_a_stale_handle_with_a_reused_ref_cannot_renew_another_sessions_writer(env):
    stale = await take(env, "conn-1")
    async with env.sessions() as db:
        await writer.release(db, stale.reservation.id, holder_ref="conn-1", reason="detach", now=T0, actor=ACTOR)
    current = await take(env, "conn-1", session_id=2, at=T0 + timedelta(seconds=1))
    async with env.sessions() as db:
        assert await writer.hold(db, stale.reservation.id, holder_ref="conn-1", now=T0 + timedelta(seconds=2)) is False
    with pytest.raises(writer.WriterLost):
        await write(env, stale, b"into session 1", at=T0 + timedelta(seconds=2))
    await write(env, current, b"into session 2", at=T0 + timedelta(seconds=2))
    assert env.sent == [b"into session 2"]


async def test_a_stale_release_with_a_reused_ref_leaves_another_sessions_writer(env):
    stale = await take(env, "conn-1")
    async with env.sessions() as db:
        await writer.release(db, stale.reservation.id, holder_ref="conn-1", reason="detach", now=T0, actor=ACTOR)
    current = await take(env, "conn-1", session_id=2, at=T0 + timedelta(seconds=1))
    async with env.sessions() as db:
        await writer.release(db, stale.reservation.id, holder_ref="conn-1", reason="disconnect", now=T0, actor=ACTOR)
        live = await db.get(Reservation, current.reservation.id)
        assert (live.released_at, live.release_reason) == (None, None)


async def test_a_displaced_holders_release_keeps_the_break_glass_record(env):
    first = await take(env, "tab-a")
    await take(env, "break-glass-1", kind="emergency", at=T0 + timedelta(seconds=1))
    async with env.sessions() as db:
        await writer.release(db, first.reservation.id, holder_ref="tab-a", reason="detach",
                             now=T0 + timedelta(seconds=2), actor=ACTOR)
        reasons = (await db.scalars(select(FactoryAuditEvent.sanitized_reason).where(
            FactoryAuditEvent.event_kind == "supervisor_writer.release"))).all()
    assert (await rows(env))["tab-a"] == (False, "break_glass")
    assert reasons == ["break_glass"]


async def test_heartbeat_by_another_holder_fails(env):
    first = await take(env, "tab-a")
    with pytest.raises(writer.WriterLost):
        await write(env, first, b"spoofed", at=T0 + timedelta(seconds=1), ref="tab-b")
    assert env.sent == []


async def test_heartbeats_keep_the_writer_and_silence_ends_it(env):
    first = await take(env, "tab-a")
    for second in (30, 80):  # each send renews the reservation
        await write(env, first, b"x", at=T0 + timedelta(seconds=second))
    with pytest.raises(writer.WriterLost):
        await write(env, first, b"y", at=T0 + timedelta(seconds=80 + writer.WRITER_TIMEOUT_SECONDS + 1))
    assert env.sent == [b"x", b"x"]


async def test_concurrent_acquire_one_wins(env):
    results = await asyncio.gather(take(env, "tab-a"), take(env, "tab-b"), return_exceptions=True)
    assert sorted(type(result).__name__ for result in results) == ["Acquired", "WriterBusy"]
    assert sum(live for live, _reason in (await rows(env)).values()) == 1


async def test_the_emergency_key_takes_over_a_live_holder(env):
    first = await take(env, "tab-a")
    emergency = await take(env, "break-glass-1", kind="emergency", at=T0 + timedelta(seconds=1))
    assert emergency.displaced == ("tab-a",)
    assert await rows(env) == {"tab-a": (False, "break_glass"), "break-glass-1": (True, None)}
    with pytest.raises(writer.WriterLost):
        await write(env, first, b"from a", at=T0 + timedelta(seconds=2))
    async with env.sessions() as db:
        events = [(row.event_kind, row.sanitized_reason, row.after_values["holder_kind"]) for row in (await db.scalars(
            select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind.like("supervisor_writer.%"))
            .order_by(FactoryAuditEvent.id))).all()]
    assert events[-2:] == [("supervisor_writer.release", "break_glass", "terminal"),
                           ("supervisor_writer.acquire", "break_glass", "emergency")]


async def live(env, acquired, *, at, ref="chat-1"):
    async with env.sessions() as db:
        return await writer.is_live(db, acquired.reservation.id, holder_ref=ref, now=at)


async def release_ref(env, ref, *, session_id=1, at=T0):
    async with env.sessions() as db:
        await writer.release_ref(db, session_id, holder_ref=ref, reason="done", now=at, actor=ACTOR)


async def test_is_live_renews_nothing(env):
    first = await take(env, "chat-1", kind="chat")
    assert await live(env, first, at=T0 + timedelta(seconds=30))
    async with env.sessions() as db:
        assert (await db.get(Reservation, first.reservation.id)).heartbeat_at == T0
    assert not await live(env, first, at=T0 + timedelta(seconds=30), ref="chat-2")
    await release_ref(env, "chat-1")
    assert not await live(env, first, at=T0 + timedelta(seconds=30))


async def test_old_heartbeat_is_not_live(env):
    first = await take(env, "chat-1", kind="chat")
    assert await live(env, first, at=T0 + timedelta(seconds=writer.WRITER_TIMEOUT_SECONDS))
    assert not await live(env, first, at=T0 + timedelta(seconds=writer.WRITER_TIMEOUT_SECONDS + 1))


async def test_emergency_ends_a_chat_reservation(env):
    first = await take(env, "chat-1", kind="chat")
    with pytest.raises(writer.WriterBusy) as busy:
        await take(env, "tab-a", at=T0 + timedelta(seconds=1))
    assert (busy.value.holder, busy.value.kind) == ("a chat message", "chat")
    emergency = await take(env, "break-glass-1", kind="emergency", at=T0 + timedelta(seconds=1))
    assert emergency.displaced == ("chat-1",)
    assert not await live(env, first, at=T0 + timedelta(seconds=2))
    assert await rows(env) == {"chat-1": (False, "break_glass"), "break-glass-1": (True, None)}


async def test_release_by_reference_after_an_interrupted_acquire(env, monkeypatch):
    committed = asyncio.Event()
    async with env.sessions() as db:
        commit = db.commit

        async def commit_then_stop():
            await commit()
            committed.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(db, "commit", commit_then_stop)
        task = asyncio.create_task(writer.acquire(db, session_id=1, holder_kind="chat", holder_ref="chat-1", user_id=1,
                                                  now=T0, actor=ACTOR))
        await asyncio.wait_for(committed.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert await rows(env) == {"chat-1": (True, None)}
    for _ in range(2):  # The second one finds nothing and records nothing.
        await release_ref(env, "chat-1", at=T0 + timedelta(seconds=1))
    assert await rows(env) == {"chat-1": (False, "done")}
    async with env.sessions() as db:
        events = [(row.event_kind, row.sanitized_reason, row.after_values["holder_kind"]) for row in (await db.scalars(
            select(FactoryAuditEvent).order_by(FactoryAuditEvent.id))).all()
            if row.event_kind.startswith("supervisor_writer.")]
    assert events == [("supervisor_writer.acquire", None, "chat"), ("supervisor_writer.release", "done", "chat")]


async def test_release_by_reference_leaves_other_rows(env):
    here, there = await take(env, "chat-1", kind="chat"), await take(env, "chat-1", kind="chat", session_id=2)
    await release_ref(env, "chat-2")
    assert await live(env, here, at=T0) and await live(env, there, at=T0)
    await release_ref(env, "chat-1")
    assert not await live(env, here, at=T0) and await live(env, there, at=T0)


@pytest.fixture
def waiting(monkeypatch):
    """The clock moves only by the pauses, and by 0.2 seconds for each try."""
    state = SimpleNamespace(now=100.0, tries=[], kinds=[])

    async def pause(seconds):
        assert seconds > 0
        state.now += seconds

    async def attempt():
        state.tries.append(state.now)
        state.now += 0.2
        if state.kinds:
            kind = state.kinds.pop(0)
            raise writer.WriterBusy(kind)
        return "acquired"

    state.attempt = attempt
    monkeypatch.setattr(writer, "_clock", lambda: state.now)
    monkeypatch.setattr(writer, "_pause", pause)
    return state


async def test_waiting_ends_after_twelve_seconds(waiting):
    waiting.kinds = ["chat"] * 1_000
    with pytest.raises(writer.WriterBusy) as busy:
        await writer.wait_for_chat(waiting.attempt)
    assert busy.value.kind == "chat"
    assert (waiting.tries[0], waiting.tries[-1]) == (100.0, pytest.approx(112.0))


@pytest.mark.parametrize(("kinds", "tries"), [
    (["chat", None, "chat"], 4),  # None: the holder went between the refused insert and the question who it was.
    (["terminal"], 1), (["paste"], 1), (["emergency"], 1), (["chat", "terminal"], 2),
])
async def test_only_a_chat_holder_is_waited_for(waiting, kinds, tries):
    waiting.kinds, last = list(kinds), kinds[-1]
    if last == "chat":
        assert await writer.wait_for_chat(waiting.attempt) == "acquired"
    else:
        with pytest.raises(writer.WriterBusy) as busy:
            await writer.wait_for_chat(waiting.attempt)
        assert busy.value.kind == last
    assert len(waiting.tries) == tries


class FakePanes:
    def __init__(self, record):
        self.rows = {record.tmux_session: [(record.pane_id, record.pane_pid)]}

    def panes(self):
        return self.rows

    def boot_id(self):
        return "boot"

    def process_matches(self, pid, start_time):
        return (pid, start_time) == (4242, "1234")


class KeepsRunning:
    def kill_session(self, name, *, supervisor):
        return {"killed": False}


@pytest.mark.parametrize("ending", ["stop_requested", "stopped", "lost"])
async def test_the_session_ending_releases_its_writer(env, ending):
    await take(env, "tab-a")
    async with env.sessions() as db:
        record = await db.get(SupervisorSession, 1)
        if ending == "stop_requested":  # running -> stopping, before the pane is killed
            await service.stop_record(db, record, ACTOR, probe=FakePanes(record), spawner=KeepsRunning())
        elif ending == "stopped":
            await service._finish_stop(db, record, ACTOR, "owner_stop")
        else:
            await service.mark_lost(db, record, T0, "pane_gone", ACTOR)
            await db.commit()
    assert await rows(env) == {"tab-a": (False, "session_ended")}
    async with env.sessions() as db:
        released = (await db.scalars(select(FactoryAuditEvent.sanitized_reason).where(
            FactoryAuditEvent.event_kind == "supervisor_writer.release"))).all()
    assert released == ["session_ended"]


# #3562: a terminal's typing is checked by a read and saved every 5 s. Conditions of issue comment 8243718437.
async def typed(db, acquired, *, at, ref=None):
    return await writer.hold(db, acquired.reservation.id, holder_ref=ref or acquired.reservation.holder_ref,
                             now=T0 + timedelta(seconds=at), typing=True)


async def beat(env):
    async with env.sessions() as db:
        saved = await db.scalars(select(Reservation.heartbeat_at).order_by(Reservation.id))
        return [(at - T0).total_seconds() for at in saved]


@pytest.mark.parametrize("case", ["released", "another_holder", "expired"])
async def test_the_typing_check_refuses_what_the_saved_check_refuses(env, case):
    one = await take(env, "one")
    if case == "released":
        async with env.sessions() as db:
            await writer.release(db, one.reservation.id, holder_ref="one", reason="detach", now=T0, actor=ACTOR)
    at = writer.WRITER_TIMEOUT_SECONDS + 1 if case == "expired" else 1
    async with env.sessions() as db:
        assert await typed(db, one, at=at, ref="two" if case == "another_holder" else None) is False
        assert not db.in_transaction()
    assert await beat(env) == [0]


@pytest.mark.parametrize("change", ["release", "takeover"])
async def test_the_typing_check_reads_what_another_session_committed(env, change):
    one = await take(env, "one")
    async with env.sessions() as db:
        assert await typed(db, one, at=1) is True
        await db.scalar(select(Reservation.id))  # this session has read, and its transaction is still open
        async with env.sessions() as other:
            if change == "release":
                await writer.release(other, one.reservation.id, holder_ref="one", reason="detach", now=T0, actor=ACTOR)
            else:
                await writer.acquire(other, session_id=1, holder_kind="emergency", holder_ref="key", user_id=1,
                                     now=T0, actor=ACTOR)
        assert await typed(db, one, at=2) is False
        assert not db.in_transaction()


@pytest.mark.parametrize("at,steps", [
    (4.9, ["SELECT", "commit"]),
    (5, ["SELECT", "commit", "UPDATE", "commit"]),  # the read's transaction ends before the UPDATE (#3616)
    (-30, ["SELECT", "commit", "UPDATE", "commit"]),  # a heartbeat later than now: the clock was set back
])
async def test_the_typing_check_saves_a_due_heartbeat_after_its_read(env, at, steps):
    one = await take(env, "one")
    engine, seen = env.sessions.kw["bind"].sync_engine, []

    def statement(connection, cursor, sql, *rest):
        seen.append(sql.split()[0])

    def commit(connection):
        seen.append("commit")

    event.listen(engine, "before_cursor_execute", statement)
    event.listen(engine, "commit", commit)
    async with env.sessions() as db:
        await db.scalar(select(Reservation.id))  # an open transaction of this session ends before the check reads
        assert await typed(db, one, at=at) is True
        assert not db.in_transaction()
    assert seen == ["SELECT", "commit", *steps]
    assert await beat(env) == [at if "UPDATE" in steps else 0]


@pytest.mark.parametrize("kind", ["emergency", "paste", "chat"])
async def test_only_a_terminal_is_checked_without_saving(env, kind):
    held = await take(env, "one", kind=kind)
    async with env.sessions() as db:
        assert await typed(db, held, at=1) is True
    assert await beat(env) == [1]


async def test_a_check_that_is_not_typing_saves_each_time(env):
    one = await take(env, "one")  # as the renewal, a paste over this terminal, and every other caller
    async with env.sessions() as db:
        assert await writer.hold(db, one.reservation.id, holder_ref="one", now=T0 + timedelta(seconds=1)) is True
    assert await beat(env) == [1]
