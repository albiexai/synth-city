"""#3192: a wake that the cooldown holds back is sent once, later. tmux, the process table and native state are fakes.

The two-session test also runs on PostgreSQL when SYNTH_CITY_TEST_POSTGRES_URL names an isolated, disposable database
(postgresql+asyncpg://...). Hosted CI has no PostgreSQL server, so it skips that case.
"""
from __future__ import annotations

import ast
import asyncio
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import event, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.database import Base
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, GithubOwnerObservationPause, GithubWorkItem, MailAgentSession, MailMessage,
    MailReceipt, MailTeamMember, MailWakeAttempt, TeamGithubScope,
)
from app.models.schemas import MailMessageCreate
from app.services import wake_followup_service as followup_module
from app.services.agent_mail_service import agent_mail_service
from app.services.agent_status_service import agent_status_service
from app.services.agent_team_supervisor_service import is_supervisor_message
from app.services.wake_followup_service import WakeFollowupService
from app.utils import peer_process

pytestmark = [pytest.mark.invariant, pytest.mark.asyncio]


class Clock(datetime):
    """The time of the Mail service and of the sweep."""

    current = datetime(2026, 12, 26, 12, 2, 51)

    @classmethod
    def utcnow(cls):
        return cls.current


@pytest.fixture
def outside(monkeypatch):
    """Everything outside the database: the pane, the process table, the clock and the native state."""
    monkeypatch.setattr(Clock, "current", datetime(2026, 12, 26, 12, 2, 51))
    state = SimpleNamespace(
        wakes=0, refuse=False, on_native_read=None, native=SimpleNamespace(
            activity_state="idle", idle_since=datetime(2026, 12, 26, 12, 3, 2, tzinfo=timezone.utc), waiting_input=None))

    def run(args, **options):
        if args[1] == "send-keys" and state.refuse:
            raise subprocess.CalledProcessError(1, "tmux")
        state.wakes += args[-1] == "Enter"
        return SimpleNamespace(returncode=0, stdout="%8|41000\n")

    async def for_members(db, members, *, activities=None):
        if state.on_native_read:
            await state.on_native_read()
        return {member.id: state.native for member in members}

    async def no_discovery(db, *, strict=False):
        return None

    def stamp(mapper, connection, row):
        row.created_at = row.created_at or Clock.current

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(peer_process, "pane_is_alive", lambda pid, start: start == "27")
    monkeypatch.setattr("app.services.agent_mail_service.time.sleep", lambda seconds: None)
    monkeypatch.setattr("app.services.agent_mail_service.datetime", Clock)
    monkeypatch.setattr(followup_module, "datetime", Clock)
    monkeypatch.setattr(agent_status_service, "for_members", for_members)
    monkeypatch.setattr(agent_mail_service, "sync_observed_sessions", no_discovery)
    monkeypatch.setattr(agent_mail_service, "_last_auto_nudge_at", {})
    for model in (MailReceipt, MailWakeAttempt):
        event.listen(model, "before_insert", stamp)
    yield state
    for model in (MailReceipt, MailWakeAttempt):
        event.remove(model, "before_insert", stamp)


QUESTION = (Path(__file__).resolve().parents[1] / "fixtures/native_screens/claude-question-form.txt").read_text()


@pytest.fixture
def pane(outside, monkeypatch):
    """A Claude Code input box that shows what was typed, until Enter. ``screen`` replaces the whole screen."""
    state = SimpleNamespace(typed="", question=False, screen=None, typings=0)
    run = subprocess.run

    def claude(args, **options):
        if args[1] == "capture-pane":
            rule = "─" * 40
            shown = state.screen or (QUESTION if state.question else f"{rule}\n❯ {state.typed}\n{rule}\n")
            return SimpleNamespace(returncode=0, stdout=shown)
        if "-l" in args:
            state.typings += 1
            state.typed += args[-1]
        elif args[-1] == "Enter":
            state.typed = ""
        return run(args, **options)

    monkeypatch.setattr(subprocess, "run", claude)
    return state


async def seed(db):
    """One bound builder of an autonomous team that owns a work item."""
    preset = AgentTeamPreset(name="Team", autonomy_enabled=True)
    db.add(preset)
    await db.flush()
    where = {"repo_id": "r", "repo_path": "/tmp/r", "repo_name": "r"}
    slot = AgentTeamSlot(preset_id=preset.id, display_name="b2", provider="claude-code", **where)
    scope = TeamGithubScope(preset_id=preset.id, repo_owner="o", repo_name="r", repo_path="/tmp/r")
    db.add_all([slot, scope])
    await db.flush()
    member = MailTeamMember(identity_key="slot:b2", display_name="b2", participant_kind="team_slot",
                            team_preset_id=preset.id, team_slot_id=slot.id, **where)
    item = GithubWorkItem(scope_id=scope.id, issue_number=1, issue_title="Work", issue_url="u", owner_slot_id=slot.id,
                          github_updated_at=Clock.current, dispatch_status="dispatched")
    db.add_all([member, item])
    await db.flush()
    shared = {"member_id": member.id, "provider": "claude-code", "pid": 41000, "team_preset_id": preset.id,
              "team_slot_id": slot.id, "last_seen_at": datetime(2027, 1, 1)}
    mcp = MailAgentSession(source="mcp", session_key="mcp:b2", wake_enabled=True, capability_token_hash="synthetic",
                           bound_pane_pid=41000, bound_pane_proc_start="27", **shared)
    pause = GithubOwnerObservationPause(work_item_id=item.id, wait_key="k", authority_sha256="a", status="ended",
                                        deadline=Clock.current)
    db.add_all([mcp, pause, MailAgentSession(source="observed", session_key="tmux:%8", pane_id="%8", tmux_target="t:0.0",
                                      mailbox_status="observed", **shared)])
    await db.commit()
    return SimpleNamespace(db=db, preset=preset, member=member, mcp=mcp, pause=pause)


async def mail(world, at: str, *, nudge=True):
    """A message for the builder at this time of the day, with its ordinary wake."""
    Clock.current = datetime.fromisoformat(f"2026-12-26T{at}")
    await agent_mail_service.send_message(world.db, MailMessageCreate(
        kind="message", recipient_member_id=world.member.id, body_markdown="Approval decision."), auto_nudge=nudge)


async def read_new(world):
    """Read all Mail of the last minutes. An older message stays unread and keeps the inbox from being empty."""
    await world.db.execute(update(MailReceipt).where(MailReceipt.created_at >= datetime(2026, 12, 26, 12, 2))
                           .values(read_at=Clock.current))
    await world.db.commit()


async def sweep(world, at: str):
    """One sweep of a controller that has just started: nothing in its memory."""
    Clock.current = datetime.fromisoformat(f"2026-12-26T{at}")
    agent_mail_service._last_auto_nudge_at.clear()
    return await WakeFollowupService().tick(world.db)


@pytest_asyncio.fixture
async def db(tmp_path):
    """A database file, so that each session has its own connection, as in production (#3244).

    An ordinary wake starts a task that opens a session of its own two seconds later. On one shared in-memory
    connection, the end of that session rolls back what a slow test is just writing.
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'held.db'}")
    # The file is thrown away, so nothing waits for the disk.
    event.listen(engine.sync_engine, "connect", lambda connection, _: connection.execute("PRAGMA synchronous=OFF"))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def held(db, outside):
    """The brief woke the builder at 12:02:51. It read it. The approval of 12:03:08 is held back and unread."""
    world = await seed(db)
    await mail(world, "12:00:00", nudge=False)
    await mail(world, "12:02:51")
    Clock.current += timedelta(seconds=5)
    await read_new(world)
    await mail(world, "12:03:08")
    assert outside.wakes == 1
    return world


async def test_an_approval_inside_the_cooldown_wakes_the_builder_after_it(held, outside):
    assert await sweep(held, "12:03:20") == []  # 29 seconds after the wake
    assert await sweep(held, "12:03:21") == [held.member.id]
    await sweep(held, "12:03:55")
    assert outside.wakes == 2
    rows = (await held.db.scalars(select(MailWakeAttempt).order_by(MailWakeAttempt.id))).all()
    assert [(row.source, row.reason_code, row.result) for row in rows] == [
        ("auto_nudge", "auto_nudge", "delivered"), ("auto_nudge", "cooldown:3", "refused"),
        ("auto_nudge", "held_back:2", "claimed"), ("auto_nudge", "held_back:2", "delivered")]


async def test_two_held_back_wakes_give_one_and_it_starts_a_new_cooldown(db, outside):
    held = await seed(db)
    # Nothing read, and idle since before the first wake: the re-wake is due too. Only the late wake is sent.
    outside.native.idle_since = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)
    for at in ("12:02:51", "12:03:08", "12:03:10"):
        await mail(held, at)
    await sweep(held, "12:05:00")
    assert outside.wakes == 2
    assert await db.scalar(select(MailWakeAttempt.id).where(MailWakeAttempt.source == "rewake")) is None

    await mail(held, "12:05:10")
    assert await sweep(held, "12:05:29") == []
    assert outside.wakes == 2
    await sweep(held, "12:05:30")
    await sweep(held, "12:06:01")
    assert outside.wakes == 3


@pytest.mark.parametrize("event_name, wakes", [
    ("read", 1), ("woken", 2), ("being woken", 1), ("claim too old", 1)])
async def test_what_happens_between_the_claim_and_the_delivery_stops_the_late_wake(held, outside, event_name, wakes):
    reads = []

    async def second_read():
        reads.append(1)
        if len(reads) != 2:
            return
        if event_name == "read":
            await read_new(held)
        elif event_name == "woken":
            await agent_mail_service.auto_nudge_members(held.db, {held.member.id}, bypass_cooldown=True)
        elif event_name == "being woken":  # an ordinary wake of another process is on its way
            held.db.add(MailWakeAttempt(member_id=held.member.id, actor_type="server", source="auto_nudge",
                                        reason_code="auto_nudge", correlation_id="c", result="attempted"))
            await held.db.commit()
        else:
            Clock.current += timedelta(seconds=301)  # another sweep can have taken the claim over

    outside.on_native_read = second_read
    assert await sweep(held, "12:04:00") == []
    assert (len(reads), outside.wakes) == (2, wakes)


@pytest.mark.parametrize("read_at", ["before the sweep", "during the sweep"])
async def test_a_message_that_wakes_nobody_on_purpose_gives_no_late_wake(held, outside, read_at):
    reads = []

    async def read_then_silent_mail():
        reads.append(1)
        if len(reads) == 2:  # directly before the delivery
            await read_new(held)
            await mail(held, "12:20:00", nudge=False)

    if read_at == "before the sweep":
        reads.append(1)
        await read_then_silent_mail()
    outside.on_native_read = read_then_silent_mail
    assert await sweep(held, "12:21:00") == []
    assert await sweep(held, "12:30:00") == []  # after a restart
    assert len(reads) == 2  # a settled wake is not chosen: its member's native state is not read again
    assert outside.wakes == 1


async def test_a_second_held_back_message_still_wakes_after_the_first_was_read(held, outside):
    await read_new(held)
    await mail(held, "12:03:10")
    assert await sweep(held, "12:04:00") == [held.member.id]
    await sweep(held, "12:05:00")
    assert outside.wakes == 2


async def test_a_held_back_wake_that_names_no_message_is_only_recorded(db, outside):
    world = await seed(db)
    await mail(world, "12:02:51")
    await mail(world, "12:03:08", nudge=False)
    await agent_mail_service.auto_nudge_members(db, {world.member.id})
    outside.native.idle_since = datetime(2026, 12, 26, 12, 3, 2, tzinfo=timezone.utc)
    assert await sweep(world, "12:04:00") == []
    assert (await db.get(MailWakeAttempt, 2)).reason_code == "cooldown"
    assert outside.wakes == 1


async def test_a_second_wake_for_the_pane_waits_for_the_first_enter(store, outside, pane, monkeypatch):
    async with store() as first, store() as second:
        world = await seed(first)
        await mail(world, "12:00:00", nudge=False)
        loop, events = asyncio.get_running_loop(), []
        at_enter, release = asyncio.Event(), asyncio.Event()
        run = subprocess.run

        def tmux(args, **options):
            if "-l" in args:
                events.append("type")
            elif args[-1] == "Enter":
                if not at_enter.is_set():  # the first Enter waits here, in the send's own thread
                    loop.call_soon_threadsafe(at_enter.set)
                    asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=10)
                events.append("enter")
            return run(args, **options)

        def wake(db, **options):
            return agent_mail_service._wake_member(db, world.member.id, Clock.current, **options)

        async def guard():
            events.append("guard of the second")
            if len(events) == 1:  # the pane is still free: the first wake takes it now
                started.append(asyncio.create_task(wake(first)))
                async with asyncio.timeout(10):
                    await at_enter.wait()
            return True

        monkeypatch.setattr(subprocess, "run", tmux)
        started = []
        waiting = asyncio.create_task(wake(second, delivery_guard=guard))
        async with asyncio.timeout(10):
            await at_enter.wait()
        done, _ = await asyncio.wait({waiting}, timeout=1)
        assert not done and events == ["guard of the second", "type"]
        release.set()
        async with asyncio.timeout(10):
            await asyncio.gather(waiting, *started)
    assert events == ["guard of the second", "type", "enter", "guard of the second", "type", "enter"]


WAKES = {  # each call and the message that it names; a wake with "bypass" has no cooldown and is never held back
    "api/v1/agent_mail.py": ["[response.request_message_id]", "[message.id]", "[linked.id]"],
    "services/agent_mail_service.py": ["[message.id]"],
    "services/campaign_ask_service.py": ["[sent_id]"],
    "services/campaign_finish_service.py": ["list(recipients.values())"],
    "services/campaign_pace_service.py": ["[message_id]"],
    "services/github_approval_service.py": ["bypass", "bypass", "bypass"],
    "services/github_coordination_service.py": ["[message.id]"],
    "services/github_dispatch_service.py": ["bypass", "bypass", "[message.id]", "[message.id]"],
    "services/github_review_round_service.py": ["[message_id]"],
    "services/github_verification_service.py": ["[wake[1]]"],
}


async def test_every_wake_names_its_message():
    app, found = Path(followup_module.__file__).parents[1], {}
    for path in sorted(app.rglob("*.py")):
        calls = [node for node in ast.walk(ast.parse(path.read_text())) if isinstance(node, ast.Call)
                 and getattr(node.func, "attr", "") == "auto_nudge_members"]
        for call in sorted(calls, key=lambda node: node.lineno):
            named = {keyword.arg: ast.unparse(keyword.value) for keyword in call.keywords}
            origin = named.get("message_ids") or ("bypass" if named.get("bypass_cooldown") == "True" else None)
            found.setdefault(str(path.relative_to(app)), []).append(origin)
    assert found == WAKES


DEFERRALS = {  # what changes, its value that stops a wake, its value that allows one
    "working": ("native", "activity_state", "working", "idle"),
    "stopped": ("native", "activity_state", "stopped", "idle"),
    "unknown": ("native", "activity_state", "unknown", "idle"),
    "idle without a time": ("native", "idle_since", None, datetime(2026, 12, 26, 12, tzinfo=timezone.utc)),
    "open question": ("native", "waiting_input", object(), None),
    "follow-up off": ("preset", "wake_followup_enabled", False, None),
    "autonomy off": ("preset", "autonomy_enabled", False, True),
    "wake opt-out": ("mcp", "wake_enabled", False, True),
    "observation pause": ("pause", "status", "paused", "ended"),
    "HOLD": ("settings", "github_coordination_hold_paths", ["/dev/null"], []),
}


@pytest.mark.parametrize("moment", ["before the sweep", "during the sweep"])
@pytest.mark.parametrize("name", DEFERRALS)
async def test_a_member_that_must_not_be_woken_now_stays_a_candidate(
        held, outside, monkeypatch, caplog, name, moment):
    target, field, blocked, allowed = DEFERRALS[name]
    monkeypatch.setattr(settings, "github_coordination_hold_paths", [])
    owner = {"native": outside.native, "settings": settings}.get(target) or getattr(held, target)
    member_id, reads = held.member.id, []

    async def change(value):
        setattr(owner, field, value)
        await held.db.commit()

    async def second_read():  # the first read is for the choice, the second one directly before the delivery
        reads.append(1)
        if len(reads) == 2:
            await change(blocked)

    if moment == "before the sweep":
        await change(blocked)
    else:
        outside.on_native_read = second_read
    assert await sweep(held, "12:04:00") == []
    assert "Wake follow-up failed" not in caplog.text  # a sweep that fails also returns []
    assert outside.wakes == 1

    outside.on_native_read = None
    await change(allowed)
    # The next sweep finds a claim that was given back. A deferral has no age limit: more than a day later is fine.
    Clock.current = datetime(2026, 12, 26, 12, 5) if reads else datetime(2026, 12, 28)
    woken = await WakeFollowupService().tick(held.db)
    assert "Wake follow-up failed" not in caplog.text
    assert woken == [member_id]
    assert outside.wakes == 2


@pytest.mark.parametrize("last_step, wakes", [("claimed", 2), ("attempted", 1)])
async def test_a_controller_that_stopped_before_the_send_is_repeated_and_an_unknown_send_is_not(
        held, outside, last_step, wakes):
    for result in ("claimed", "attempted")[:1 if last_step == "claimed" else 2]:
        held.db.add(MailWakeAttempt(
            member_id=held.member.id, actor_type="server", source="auto_nudge", reason_code="held_back:2",
            correlation_id=result, result=result, created_at=datetime(2026, 12, 26, 12, 3, 30)))
    await held.db.commit()
    assert await sweep(held, "12:08:29") == []  # another process can still work on its claim
    await sweep(held, "12:08:31")
    assert outside.wakes == wakes


async def test_a_wake_that_the_transport_refused_is_not_repeated(held, outside):
    outside.refuse = True
    assert await sweep(held, "12:04:00") == []
    outside.refuse = False
    outside.on_native_read = AsyncMock()
    assert await sweep(held, "12:05:00") == []
    outside.on_native_read.assert_not_awaited()
    assert outside.wakes == 1
    assert (await held.db.get(MailWakeAttempt, 2)).failure_code == "wake_transport_failed"


async def test_a_late_wake_that_finds_other_input_is_tried_again(held, outside, pane):
    pane.typed = "a note of my own"
    assert await sweep(held, "12:04:00") == [] and outside.wakes == 1
    pane.typed = ""
    assert await sweep(held, "12:05:00") == [held.member.id] and outside.wakes == 2


async def add_leader(world):
    """A Leader and a Supervisor for the team, and a follow-up delay of 5 minutes."""
    where = {"repo_id": "r", "repo_path": "/tmp/r", "repo_name": "r"}
    slot = AgentTeamSlot(preset_id=world.preset.id, display_name="lead", provider="claude-code", **where)
    world.db.add(slot)
    await world.db.flush()
    world.db.add(MailTeamMember(identity_key="slot:lead", display_name="lead", participant_kind="team_slot",
                                team_preset_id=world.preset.id, team_slot_id=slot.id, **where))
    world.preset.leader_slot_id, world.preset.supervisor_actor_id = slot.id, 6
    world.preset.wake_followup_delay_seconds = 300
    await world.db.commit()


async def notices(world):
    """The Leader's notice and then the Supervisor's one."""
    return list((await world.db.scalars(select(MailMessage).where(
        MailMessage.delivery_key.like("rewake-notice:%")).order_by(MailMessage.delivery_key))).all())


async def audit(world):
    return list((await world.db.execute(select(MailWakeAttempt.reason_code, MailWakeAttempt.result)
                                        .order_by(MailWakeAttempt.id))).all())


@pytest.mark.parametrize("holds", ["a draft", "an open question"])
async def test_a_late_wake_that_input_blocks_ends_in_one_notice_to_each(held, outside, pane, holds):
    await add_leader(held)
    pane.typed, pane.question = "a note of my own", holds == "an open question"
    await sweep(held, "12:04:00")
    rows = await audit(held)
    assert rows[-2:] == [("held_back:2", "cancelled"), ("held_back:2", "deferred")]

    await sweep(held, "12:08:59")
    assert await notices(held) == []
    for minute in range(9, 19):
        await sweep(held, f"12:{minute:02}:00")

    assert await audit(held) == rows
    leader, supervisor = await notices(held)
    assert leader.delivery_key.endswith(":leader") and supervisor.delivery_key.endswith(":supervisor")
    for message in (leader, supervisor):
        assert "b2" in message.body_markdown and "#1" in message.body_markdown
        assert "unsent input or shows an open question" in message.body_markdown
        assert "re-w" not in message.body_markdown.lower()
    assert leader.subject == "A wake cannot be sent: b2"
    assert supervisor.subject == "Re-wake without activity" and is_supervisor_message(supervisor)
    assert (pane.typings, outside.wakes) == (0, 1)


@pytest.mark.parametrize("freed_at, sent", [("12:05:00", 0), ("12:10:00", 2)])
async def test_the_late_wake_goes_out_once_when_the_box_is_free(held, outside, pane, freed_at, sent):
    await add_leader(held)
    pane.typed = "a note of my own"
    await sweep(held, "12:04:00")
    if sent:
        await sweep(held, "12:09:30")
    pane.typed = ""
    assert await sweep(held, freed_at) == [held.member.id]
    outside.native.idle_since = datetime(2026, 12, 26, 12, 30, tzinfo=timezone.utc)  # the member then acted
    for at in ("12:20:00", "12:40:00"):
        assert await sweep(held, at) == []
    assert (outside.wakes, len(await notices(held))) == (2, sent)


@pytest.mark.parametrize("instead", ["read the Mail", "unknown state", "acted", "box unreadable"])
async def test_a_blocked_wake_gives_no_notice_without_proof(held, outside, pane, instead):
    await add_leader(held)
    pane.typed = "a note of my own"
    await sweep(held, "12:04:00")
    known = vars(outside.native).copy()
    if instead == "read the Mail":
        Clock.current += timedelta(minutes=1)
        await read_new(held)
        pane.typed = ""
    elif instead == "unknown state":
        outside.native.activity_state = "unknown"
    elif instead == "acted":
        outside.native.idle_since = datetime(2026, 12, 26, 12, 5, tzinfo=timezone.utc)
    else:  # the late wake cannot go now, the member is idle, and the screen is not recognised
        held.pause.status, pane.screen = "paused", "a screen of a later version"
        await held.db.commit()

    await sweep(held, "12:10:00")

    assert await notices(held) == []
    assert outside.wakes == 1
    if instead != "read the Mail":  # the control: with the proof the notice goes out
        vars(outside.native).update(known)
        pane.screen, held.pause.status = None, "ended"
        await held.db.commit()
        await sweep(held, "12:11:00")
        assert len(await notices(held)) == 2


@pytest_asyncio.fixture(params=["sqlite", "postgresql"])
async def store(request, tmp_path):
    """A session maker on an empty database that several sessions share."""
    if request.param == "sqlite":
        engine, schema = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'mail.db'}"), None
    else:
        url = os.environ.get("SYNTH_CITY_TEST_POSTGRES_URL", "")
        if not url:
            pytest.skip("Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated PostgreSQL database")
        schema = f"t3192_{uuid4().hex}"
        admin = create_async_engine(url)
        async with admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()
    if schema:
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


@pytest.mark.parametrize("after_a_deferral", [False, True])
async def test_two_overlapping_sweeps_send_one_late_wake(store, outside, pane, monkeypatch, after_a_deferral):
    async with store() as first, store() as second:
        world = await seed(first)
        member_id = world.member.id
        await mail(world, "12:02:51")
        await read_new(world)
        await mail(world, "12:03:08")
        if after_a_deferral:
            pane.typed = "a note of my own"
            assert await sweep(world, "12:03:40") == []
            pane.typed = ""
        Clock.current = datetime(2026, 12, 26, 12, 4)
        chosen, checked, both_checked = asyncio.Barrier(2), [], asyncio.Event()
        ready = WakeFollowupService._may_wake_held_back

        async def together(self, db, *args, **options):
            answer = await ready(self, db, *args, **options)
            if options:
                return answer
            async with asyncio.timeout(10):
                await chosen.wait()  # both sweeps have chosen the member before either one claims it
            check = db.scalar

            async def scalar(statement):  # the check for another claim, inside the claim
                db.scalar, found = check, await check(statement)
                checked.append(found)
                if len(checked) == 2:
                    both_checked.set()
                try:  # without a lock both check first and then write; with one, the other sweep waits for this commit
                    await asyncio.wait_for(both_checked.wait(), 0.5)
                except TimeoutError:
                    pass
                return found

            db.scalar = scalar
            return answer

        monkeypatch.setattr(WakeFollowupService, "_may_wake_held_back", together)
        # Two services: the lock inside one process does not help two processes.
        woken = await asyncio.gather(WakeFollowupService().tick(first), WakeFollowupService().tick(second))
        rows = await second.scalars(select(MailWakeAttempt.result).where(MailWakeAttempt.reason_code == "held_back:2"))
        earlier = ["cancelled", "deferred"] if after_a_deferral else []
        assert (sorted(woken), checked) == ([[], [member_id]], [False, True])
        assert sorted(rows) == sorted([*earlier, "claimed", "delivered"])
    assert outside.wakes == 2
