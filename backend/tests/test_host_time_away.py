"""The time away of the factory: found, recorded, and told to the Supervisor of each team (#3448)."""
import asyncio
import json
import logging
import os
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException, Response
from sqlalchemy import event, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.operations import get_host_report
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, Base, FactoryInstance, GithubAttemptScopeRevision, GithubWorkItem, HostGap,
    HostGapTeam, HostReading, MailAgentSession, MailExternalActor, MailMessage, MailTeamMember, TeamGithubScope,
)
from app.services import end_times, host_time_away as module
from app.services.agent_team_supervisor_service import is_supervisor_message, supervisor_inbox
from app.services.host_monitoring_storage import prune_host_readings
from app.services.host_time_away import Clocks, TimeAway
from app.services.instance_identity import install_factory_instance, read_factory_instance_id

pytestmark = pytest.mark.asyncio
HOUR = 3600


@pytest.fixture(scope="module")
def empty_database(tmp_path_factory):
    """The whole schema takes seconds, so it is made once and copied."""
    path = tmp_path_factory.mktemp("away") / "empty.db"

    async def make():
        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await install_factory_instance(conn)
        await engine.dispose()

    asyncio.run(make())
    return path


@pytest_asyncio.fixture
async def away_db(empty_database, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{shutil.copy(empty_database, tmp_path / 'away.db')}")
    event.listen(engine.sync_engine, "connect", lambda connection, _: connection.execute("PRAGMA synchronous=OFF"))
    session = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)  # as in app.database
    async with session() as db:
        factory_id = await read_factory_instance_id(db)
    yield session, factory_id
    await engine.dispose()


class Host:
    """The clocks of a computer. Only a test moves them."""

    def __init__(self):
        self.now = Clocks(uuid4(), 5000.0, 4000.0, datetime(2026, 12, 31, 12))
        self.unread = False

    def __call__(self):
        if not self.unread:
            return self.now
        real = module.read_clocks()  # here it does not find its file
        return real and self.now._replace(boot_id=real.boot_id)

    def _move(self, boot=0, awake=0, wall=0):
        now = self.now
        self.now = Clocks(now.boot_id, now.boot + boot, now.awake + awake, now.wall + timedelta(seconds=wall))

    def run(self, seconds):
        self._move(seconds, seconds, seconds)

    def sleep(self, seconds):
        self._move(seconds, 0, seconds)

    def set_clock(self, seconds):
        self._move(wall=seconds)

    def restart(self, seconds, up=20.0):
        """The computer is away for ``seconds``. The controller starts ``up`` seconds after the new boot."""
        self.now = Clocks(uuid4(), up, up, self.now.wall + timedelta(seconds=seconds))


@pytest.fixture
def host(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "BOOT_ID", tmp_path / "missing")
    from app.services.github_dispatch_service import github_dispatch_service
    monkeypatch.setattr(github_dispatch_service, "_available_memory_mb", lambda: 999_999)
    return Host()


async def rows(session, model, *order):
    async with session() as db:
        return list(await db.scalars(select(model).order_by(*(order or [model.id]))))


async def add_team(session, supervisor=None, *, autonomy=False, work=None):
    """A Leader and a builder. ``work`` is the status of an issue that the builder owns."""
    async with session.begin() as db:
        if supervisor and await db.get(MailExternalActor, supervisor) is None:
            db.add(MailExternalActor(id=supervisor, actor_key=uuid4().hex, display_name="S", token_hash="h"))
            await db.flush()
        team = AgentTeamPreset(name="T", supervisor_actor_id=supervisor, autonomy_enabled=autonomy)
        db.add(team)
        await db.flush()
        slots = [AgentTeamSlot(preset_id=team.id, position=n, display_name=name, provider="claude-code",
                               repo_id="r", repo_path="/r", repo_name="r") for n, name in enumerate(("Leader", "B1"))]
        db.add_all(slots)
        await db.flush()
        team.leader_slot_id = slots[0].id
        for slot in slots:
            db.add(MailTeamMember(identity_key=uuid4().hex, repo_id="r", repo_path="/r", repo_name="r",
                                  display_name=slot.display_name, team_preset_id=team.id, team_slot_id=slot.id))
        if work:
            scope = TeamGithubScope(preset_id=team.id, repo_owner="o", repo_name=f"r{team.id}", repo_path="/r")
            db.add(scope)
            await db.flush()
            db.add(GithubWorkItem(scope_id=scope.id, issue_number=1, issue_title="i", issue_url="u",
                                  github_updated_at=datetime(2026, 12, 31), dispatch_status=work,
                                  owner_slot_id=slots[1].id))
        return SimpleNamespace(id=team.id, leader=slots[0].id, builder=slots[1].id)


async def answer(session, slot_id, at, *, inbox=True, **fields):
    """The agent of the slot registers a new Mail session, and reads its inbox."""
    async with session.begin() as db:
        member = await db.scalar(select(MailTeamMember).where(MailTeamMember.team_slot_id == slot_id))
        db.add(MailAgentSession(**{
            "member_id": member.id, "provider": "claude-code", "source": "mcp", "session_key": uuid4().hex,
            "pid": os.getpid(), "team_preset_id": member.team_preset_id, "team_slot_id": slot_id,
            "last_seen_at": at, **fields}))
        if inbox:
            member.last_inbox_checked_at = at


async def run(session, host):
    """A controller that runs. Its start alone stores nothing."""
    controller = TimeAway(session, host)
    for _ in range(2):
        await controller.check()
    return controller


def stores_fail(patch):
    patch.setattr(TimeAway, "_follow_teams", lambda *_: (_ for _ in ()).throw(RuntimeError("stopped")))


async def asleep(engine, monkeypatch, *, hours=13, record=True, set_back=timedelta(), awake=0,
                 blind=False):
    """The factory slept and wakes now. The services read the real clock, so the start of the test is in the past.

    The controller is the one that the services ask. ``record`` is None when its store failed, and False when it has
    not noticed the gap. The wall clock can be ``set_back`` at the wake,
    and the factory can be ``awake`` for some hours since. ``blind``: until now a controller ran without the boot ID."""
    session = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with session.begin() as db:
        if await db.get(FactoryInstance, 1) is None:
            db.add(FactoryInstance(id=1, instance_id=uuid4()))
    host = Host()
    host.now = host.now._replace(wall=datetime.utcnow() - timedelta(hours=hours + awake) + set_back)
    controller = await run(session, host)
    if blind:
        monkeypatch.setattr(module, "BOOT_ID", Path("/dev/null"))  # it holds no ID
        host.unread, controller = True, TimeAway(session, host)
        for _ in range(2):
            await controller.check()
    host.sleep(hours * HOUR)
    host.now = host.now._replace(wall=host.now.wall - set_back)
    with monkeypatch.context() as patch:
        if record is None:
            stores_fail(patch)
        for _ in range(1 + awake * 60):
            if record is not False:
                await controller.check()
            host.run(60 if awake else 0)
    if blind:
        host.unread, controller = False, TimeAway(session, host)
        await controller.check()
    monkeypatch.setattr(end_times, "reader", controller)
    return controller, host


async def start_without_database(monkeypatch):
    """The first check of the controller found no database, so the time away is not known yet."""
    def broken():
        raise OSError("disk full")

    controller = TimeAway(broken, Host())
    await controller.check()
    monkeypatch.setattr(end_times, "reader", controller)


async def started(session):
    return [row.started_at for row in await rows(session, HostGapTeam, HostGapTeam.gap_id, HostGapTeam.preset_id)]


async def reminders(session):
    return [row.payload["gap_id"] for row in await rows(session, MailMessage)
            if row.payload["notice"] == "host_team_not_started"]


OUTAGES = {
    "restart of the computer": (lambda host: host.restart(13 * HOUR), True, "computer"),
    "sleep": (lambda host: host.sleep(13 * HOUR), False, "sleep"),
    "sleep, then a start of the controller": (lambda host: host.sleep(13 * HOUR), True, "sleep"),
    "stop of the controller": (lambda host: host.run(13 * HOUR), True, "controller"),
    "the controller hangs": (lambda host: host.run(13 * HOUR), False, "controller"),
}


@pytest.mark.parametrize(("outage", "new_controller", "reason"), OUTAGES.values(), ids=OUTAGES)
async def test_an_outage_is_recorded_and_told_once_to_each_supervisor(
        away_db, host, outage, new_controller, reason):
    session, factory_id = away_db
    teams = [await add_team(session, supervisor) for supervisor in (6, 6, 7, None)]
    controller = await run(session, host)
    before = host.now
    outage(host)
    after = host.now
    if new_controller:
        controller = TimeAway(session, host)
        async with controller.running():  # what starts after it, such as the scheduler, finds the gap
            assert len(await rows(session, HostGap)) == 1
    for _ in range(3):
        await controller.check()
        host.run(30)
    await TimeAway(session, host).check()

    gap, = await rows(session, HostGap)
    assert (gap.factory_id, gap.kind, gap.started_at, gap.ended_at) == (factory_id, reason, before.wall, after.wall)
    assert (gap.previous_boot_id, gap.boot_id) == (before.boot_id, after.boot_id)
    notices = await rows(session, MailMessage)
    assert [(row.audience_id, row.payload["supervisor_actor_id"]) for row in notices] == [
        (str(team.id), supervisor) for team, supervisor in zip(teams, (6, 6, 7))]
    assert all("2026-12-31 12:00 UTC" in row.body_markdown and "2027-01-01 01:00 UTC" in row.body_markdown
               and str(before.boot_id) not in str((row.body_markdown, row.payload)) for row in notices)
    # Only a restart of the computer ends the agents.
    assert len(await started(session)) == (len(teams) if reason == "computer" else 0)


async def advance_checks(controller, host, seconds):
    for _ in range(seconds // 30):
        host.run(30)
        await controller.check()


@pytest.mark.parametrize("new_controller", [False, True])
@pytest.mark.parametrize("unknown_for", [30, 600])
async def test_outage_timer_wait_same_boot(away_db, host, new_controller, unknown_for):
    session, _ = away_db
    team = await add_team(session, 6)
    controller = await run(session, host)
    assert not controller.timers_wait(team.id)
    if new_controller:
        host.run(13 * HOUR)
        controller = TimeAway(session, host)
    else:
        host.sleep(13 * HOUR)
        assert controller.timers_wait(team.id)  # scheduler wakes before the clock reader
    await controller.check()
    assert controller.timers_wait(team.id)
    await advance_checks(controller, host, 300)
    host.unread = True
    controller = TimeAway(session, host)  # restart with an unreadable boot ID during the wait
    await controller.check()
    assert controller.timers_wait(team.id)
    await advance_checks(controller, host, unknown_for)
    assert controller.timers_wait(team.id)  # even if the deadline may have elapsed, comparison is still open
    host.unread = False
    await controller.check()
    host.set_clock(-HOUR)
    if unknown_for < 600:
        await advance_checks(controller, host, 570 - unknown_for)
        assert controller.timers_wait(team.id)
        await advance_checks(controller, host, 30)
    assert not controller.timers_wait(team.id)
    host.set_clock(13 * HOUR)
    assert not controller.timers_wait(team.id)


async def test_outage_timer_wait_two_teams_restarts(away_db, host):
    session, _ = away_db
    first, second = [await add_team(session, 6, work="dispatched") for _ in range(2)]
    await run(session, host)
    host.restart(13 * HOUR)
    controller = await run(session, host)
    assert all(controller.timers_wait(team.id) for team in (first, second))
    await _both_but(session, first, host.now.wall)
    await controller.check()
    await advance_checks(controller, host, 300)
    await answer(session, second.leader, host.now.wall)
    host.restart(13 * HOUR)  # the first team's old answers and remaining grace no longer count
    controller = await run(session, host)
    assert all(controller.timers_wait(team.id) for team in (first, second))
    await _both_but(session, first, host.now.wall)
    await controller.check()
    await advance_checks(controller, host, 870)
    host.unread = True
    controller = TimeAway(session, host)  # both known waits survive an unreadable boot ID
    await controller.check()
    assert all(controller.timers_wait(team.id) for team in (first, second))
    host.unread = False
    await controller.check()
    await advance_checks(controller, host, 30)
    assert not controller.timers_wait(first.id)
    assert controller.timers_wait(second.id)


async def test_no_boot_id_without_known_wait_does_not_hold_timers(away_db, host):
    session, _ = away_db
    team = await add_team(session, 6)
    host.unread = True
    controller = await run(session, host)
    assert not controller.timers_wait(team.id)
    assert not await rows(session, HostGap)


@pytest.mark.parametrize(("outage", "recorded", "told"), [
    (lambda host: host.run(119), 0, 0), (lambda host: host.run(120), 1, 0),
    (lambda host: host.sleep(299), 1, 0), (lambda host: host.sleep(300), 1, 1),
    (lambda host: host.restart(25), 1, 1),
], ids=["controller 119 s", "controller 120 s", "sleep 299 s", "sleep 300 s", "computer 25 s"])
async def test_a_short_outage(away_db, host, outage, recorded, told):
    session, _ = away_db
    await add_team(session, 6)
    await run(session, host)
    outage(host)
    await TimeAway(session, host).check()
    assert (len(await rows(session, HostGap)), len(await rows(session, MailMessage))) == (recorded, told)


async def test_controllers_that_end_right_after_their_start_do_not_end_an_outage(away_db, host):
    session, _ = away_db
    await run(session, host)
    for gaps in (0, 0, 0, 0, 1):
        host.run(25)
        await TimeAway(session, host).check()
        assert len(await rows(session, HostGap)) == gaps
    gap, = await rows(session, HostGap)
    assert gap.ended_at - gap.started_at == timedelta(seconds=125)


@pytest.mark.parametrize("new_controller", [False, True], ids=["running", "at a start"])
@pytest.mark.parametrize(("seconds", "logged"), [(HOUR, True), (-HOUR, False), (13 * HOUR, True), (-48 * HOUR, False)],
                         ids=["summer time", "winter time", "set forward", "set back"])
async def test_a_changed_clock_is_no_outage(away_db, host, caplog, seconds, logged, new_controller):
    session, _ = away_db
    await add_team(session, 6)
    controller = await run(session, host)
    host.run(30)
    host.set_clock(seconds)
    controller = TimeAway(session, host) if new_controller else controller
    await controller.check()
    await controller.check()
    assert not await rows(session, HostGap) and not await rows(session, MailMessage)
    lines = [record.getMessage() for record in caplog.records if "clock" in record.getMessage()]
    assert len(lines) == logged and all(str(seconds) in line for line in lines)

    host.set_clock(seconds)  # and in an outage it does not change the length
    host.run(HOUR)
    await TimeAway(session, host).check()
    gap, = await rows(session, HostGap)
    assert (gap.ended_at - gap.started_at, gap.ended_at) == (timedelta(hours=1), host.now.wall)


@pytest.mark.parametrize(("seconds", "up", "away"), [
    (72 * HOUR, 20.0, timedelta(hours=72)), (-HOUR, 600.0, timedelta(minutes=10)),
], ids=["more than 48 hours", "a wrong clock"])
async def test_a_restart_with_an_old_note_or_a_wrong_clock(away_db, host, seconds, up, away):
    """With a wrong clock, the time away is at least the time since the new boot."""
    session, factory_id = away_db
    await run(session, host)
    host.restart(seconds, up)
    async with session.begin() as db:
        await prune_host_readings(db, factory_id, now=host.now.wall)  # another service can be first
    await TimeAway(session, host).check()
    gap, = await rows(session, HostGap)
    assert (gap.kind, gap.ended_at - gap.started_at) == ("computer", away)


@pytest.mark.parametrize("unread", [1, 240], ids=["one check", "two hours"])
@pytest.mark.parametrize(("outage", "new_controller", "reasons", "told"), [
    (lambda host: None, False, [], 0), (lambda host: host.sleep(HOUR), False, ["sleep"], 1),
    (lambda host: host.run(119), True, [], 0), (lambda host: host.run(120), True, ["controller"], 0),
    (lambda host: host.run(300), True, ["controller"], 1), (lambda host: host.restart(HOUR), True, ["computer"], 1),
], ids=["no outage", "sleep", "controller 119 s", "controller 120 s", "controller 300 s", "computer"])
async def test_checks_without_the_boot_id_change_no_outage(
        away_db, host, outage, new_controller, reasons, told, unread):
    session, _ = away_db
    await add_team(session, 6)
    controller = await run(session, host)
    before = host.now
    outage(host)
    after = host.now
    controller = TimeAway(session, host) if new_controller else controller
    host.unread = True
    for _ in range(unread):
        await controller.check()
        host.run(30)
    host.unread = False
    for _ in range(2):
        await controller.check()
    assert [(gap.kind, gap.started_at, gap.ended_at, gap.previous_boot_id, gap.boot_id) for gap in await rows(
        session, HostGap)] == [(reason, before.wall, after.wall, before.boot_id, after.boot_id) for reason in reasons]
    assert len(await rows(session, MailMessage)) == told


@pytest.mark.parametrize("never", [False, True], ids=["read before", "never read"])
@pytest.mark.parametrize(("outage", "reasons"), [
    (lambda host: host.run(1), []), (lambda host: host.sleep(HOUR), ["sleep"]),
    (lambda host: host.restart(HOUR), ["computer"]),
], ids=["no outage", "sleep", "computer"])
async def test_a_controller_without_the_boot_id_is_no_outage_for_the_next_one(away_db, host, outage, reasons, never):
    session, _ = away_db
    await add_team(session, 6)
    controller = await run(session, host)
    controller = TimeAway(session, host) if never else controller
    note = (await rows(session, HostReading))[0].values
    host.unread = True
    await controller.check()
    assert (await rows(session, HostReading))[0].values == note  # a start changes nothing
    for _ in range(10):
        host.run(30)
        await controller.check()
    outage(host)
    host.unread = False
    await run(session, host)
    assert [gap.kind for gap in await rows(session, HostGap)] == reasons
    assert len(await rows(session, MailMessage)) == len(reasons)


async def test_a_database_that_fails_is_no_outage_and_loses_none(away_db, host):
    session, _ = away_db
    await add_team(session, 6)
    broken = False

    def sessions():
        if broken:
            raise OSError("disk full")
        return session()

    controller = await run(sessions, host)
    broken = True
    for _ in range(20):  # ten minutes without the database
        host.run(30)
        await controller.check()
    broken = False
    await controller.check()
    assert not await rows(session, HostGap)

    broken = True
    stopped = host.now.wall
    host.run(HOUR)
    controller = TimeAway(sessions, host)
    await controller.check()  # the start finds no database
    host.run(30)
    slept = host.now.wall
    host.sleep(HOUR)
    await controller.check()
    host.run(30)
    broken = False
    for _ in range(2):
        await controller.check()
    assert [(gap.kind, gap.started_at, gap.ended_at) for gap in await rows(session, HostGap)] == [
        ("controller", stopped, stopped + timedelta(hours=1)), ("sleep", slept - timedelta(seconds=30),
                                                                 slept + timedelta(hours=1))]
    assert len(await rows(session, MailMessage)) == 2


async def test_a_gap_and_its_messages_are_stored_together(away_db, host, monkeypatch):
    session, _ = away_db
    team = await add_team(session, 6)
    await run(session, host)
    host.restart(HOUR)
    controller = TimeAway(session, host)
    with monkeypatch.context() as patch:
        patch.setattr(module, "MailMessage", lambda **_: (_ for _ in ()).throw(RuntimeError("no message")))
        await controller.check()
    assert controller.timers_wait(team.id)  # a failed gap write cannot let the timer run
    assert not await rows(session, HostGap) and not await started(session)
    for _ in range(2):  # a new controller still finds it, and the next one does not find it again
        await TimeAway(session, host).check()
    assert len(await rows(session, HostGap)) == len(await rows(session, MailMessage)) == 1


async def _both_but(session, team, now, **builder):
    await answer(session, team.leader, now)
    await answer(session, team.builder, now, **builder)


async def _leader(session, team, now):
    await answer(session, team.leader, now)


STARTS = {
    "nobody": ("dispatched", lambda *_: asyncio.sleep(0), False),
    "only the Leader": ("dispatched", _leader, False),
    "only the agent with work": ("dispatched", lambda session, team, now: answer(session, team.builder, now), False),
    "one did not read its inbox": ("verifying", lambda *args: _both_but(*args, inbox=False), False),
    "one ended again": ("verifying", lambda *args: _both_but(*args, pid=2**30), False),
    "one was closed": ("verifying", lambda *args: _both_but(*args, closed_at=datetime(2027, 1, 1)), False),
    "both": ("dispatched", _both_but, True),
    "the Leader, and no open work": ("merged", _leader, True),
}


@pytest.mark.parametrize(("work", "start", "complete"), STARTS.values(), ids=STARTS)
async def test_a_team_is_started_when_the_leader_and_each_agent_with_work_answer(away_db, host, work, start, complete):
    session, _ = away_db
    team = await add_team(session, 6, work=work)
    await add_team(session, 6)  # another team, not started
    await run(session, host)
    host.restart(HOUR)
    controller = TimeAway(session, host)
    await controller.check()
    host.run(60)
    await start(session, team, host.now.wall)
    host.run(30)
    await controller.check()
    assert await started(session) == [host.now.wall if complete else None, None]


@pytest.mark.parametrize("evidence", ["session", "inbox"])
async def test_an_answer_from_before_the_restart_never_counts(away_db, host, evidence):
    """The clock is set back, so the old times look new. An old session can look alive: its process ID is used again."""
    session, _ = away_db
    team = await add_team(session, 6, work="dispatched")
    await _both_but(session, team, host.now.wall)
    await run(session, host)
    host.restart(-HOUR)
    controller = await run(session, host)
    assert await started(session) == [None]
    host.run(30)
    if evidence == "session":
        await _both_but(session, team, host.now.wall, inbox=False)
    else:
        async with session.begin() as db:
            await db.execute(update(MailTeamMember).values(last_inbox_checked_at=host.now.wall))
    await controller.check()
    assert await started(session) == [None]
    host.set_clock(-HOUR)
    await _both_but(session, team, host.now.wall)
    await controller.check()
    assert await started(session) == [host.now.wall]


@pytest.mark.parametrize("work", [None, "dispatched"], ids=["no work", "open work"])
@pytest.mark.parametrize("change", [
    lambda team, on: update(AgentTeamPreset).values(leader_slot_id=team.leader if on else None),
    lambda team, on: update(AgentTeamSlot).where(AgentTeamSlot.id == team.leader).values(enabled=on),
], ids=["not assigned", "disabled"])
async def test_a_team_without_a_leader_is_not_started(away_db, host, change, work):
    session, _ = away_db
    team = await add_team(session, 6, work=work)
    async with session.begin() as db:
        await db.execute(change(team, False))
    await run(session, host)
    host.restart(HOUR)
    controller = await run(session, host)
    await _both_but(session, team, host.now.wall)
    await controller.check()
    assert await started(session) == [None]
    async with session.begin() as db:
        await db.execute(change(team, True))
    await controller.check()
    assert await started(session) == [host.now.wall]


async def test_answers_before_and_after_the_first_boot_id_count(away_db, host):
    session, _ = away_db
    team = await add_team(session, 6, work="dispatched")
    await _both_but(session, team, host.now.wall)
    await run(session, host)
    host.restart(HOUR)
    host.unread = True
    controller = TimeAway(session, host)
    await controller.check()
    host.run(5)
    await answer(session, team.leader, host.now.wall)
    host.run(25)
    host.unread = False
    await controller.check()
    assert await started(session) == [None]
    await answer(session, team.builder, host.now.wall)
    await controller.check()
    assert await started(session) == [host.now.wall]
    host.sleep(24 * HOUR)
    await controller.check()
    assert not await reminders(session)


async def test_after_two_restarts_only_an_answer_after_the_last_one_counts(away_db, host):
    session, _ = away_db
    team = await add_team(session, 6, work="dispatched")
    await run(session, host)
    host.restart(HOUR)
    await TimeAway(session, host).check()
    for slot in (team.leader, team.builder):
        await answer(session, slot, host.now.wall)  # and the computer restarts before the next check
    host.restart(600)
    controller = TimeAway(session, host)
    await controller.check()
    assert await started(session) == [None, None]
    await answer(session, team.builder, host.now.wall)
    await controller.check()
    assert await started(session) == [None, None]
    await answer(session, team.leader, host.now.wall)
    await controller.check()
    assert await started(session) == [host.now.wall] * 2
    assert [gap.kind for gap in await rows(session, HostGap)] == ["computer"] * 2
    assert len(await rows(session, MailMessage)) == 2  # one for each restart


@pytest.mark.parametrize(("team", "answers", "expected"), [
    ({"autonomy": True}, False, 1), ({"work": "dispatched"}, False, 1), ({}, False, 0), ({"work": "merged"}, False, 0),
    ({"autonomy": True}, True, 0), ({"autonomy": True, "supervisor": None}, False, 0),
], ids=["autonomy", "open work", "not in use", "work is done", "started", "no Supervisor"])
async def test_one_more_message_after_24_hours(away_db, host, team, answers, expected):
    session, _ = away_db
    ids = await add_team(session, **{"supervisor": 6, **team})
    await run(session, host)
    host.restart(HOUR)

    async def told():
        controller = await run(session, host)
        if answers:
            await answer(session, ids.leader, host.now.wall)
        await controller.check()
        return len(await reminders(session))

    assert await told() == 0
    host.restart(24 * HOUR - 1)
    assert await told() == 0
    host.run(1)
    assert await told() == expected  # the second restart did not delay it
    for _ in range(2):
        host.restart(24 * HOUR)
        assert await told() == expected  # and further ones do not repeat it


@pytest.mark.parametrize("new_controller", [False, True], ids=["running", "new controller"])
@pytest.mark.parametrize("seconds", [24 * HOUR, -HOUR], ids=["set forward", "set back"])
async def test_a_changed_clock_does_not_move_the_24_hours(away_db, host, seconds, new_controller):
    session, _ = away_db
    await add_team(session, 6, autonomy=True)
    await run(session, host)
    host.restart(HOUR)
    controller = await run(session, host)
    for move, value, expected in ((host.run, 30, 0), (host.set_clock, seconds, 0), (host.sleep, 24 * HOUR - 31, 0),
                                  (host.run, 1, 1)):
        move(value)
        controller = TimeAway(session, host) if new_controller else controller
        for _ in range(2):
            await controller.check()
        assert len(await reminders(session)) == expected


async def test_a_team_in_use_only_later_is_reminded_after_its_next_restart(away_db, host):
    session, _ = away_db
    await add_team(session, 6)
    await run(session, host)

    async def after_a_day():
        host.restart(HOUR)
        await TimeAway(session, host).check()
        host.sleep(24 * HOUR)
        controller = TimeAway(session, host)
        await controller.check()
        async with session.begin() as db:  # its use is checked when the 24 hours are over, not later
            await db.execute(update(AgentTeamPreset).values(autonomy_enabled=True))
        await controller.check()
        return await reminders(session)

    assert await after_a_day() == []
    assert len(await after_a_day()) == 1


async def test_the_supervisor_sees_both_messages_and_no_changed_one(away_db, host):
    session, _ = away_db
    await add_team(session, 6, autonomy=True)
    await run(session, host)
    for seconds in (HOUR, 24 * HOUR):
        host.restart(seconds)
        await run(session, host)
    async with session() as db:
        seen = await supervisor_inbox(db, SimpleNamespace(id=6))
        assert sorted(row.payload["notice"] for row in seen) == [
            "host_team_not_started", "host_time_away", "host_time_away"]
        for row in await rows(session, MailMessage):
            fields = {name: getattr(row, name) for name in (
                "kind", "audience_type", "audience_id", "thread_root_id", "sender_type", "sender_member_id",
                "sender_actor_id", "recipient_member_id", "subject", "payload")}
            assert is_supervisor_message(SimpleNamespace(**fields))
            for change in ({"subject": "Other"}, {"sender_type": "member"}, {"sender_actor_id": 6},
                           {"recipient_member_id": 4}, *({"payload": {**row.payload, **wrong}} for wrong in (
                               {"extra": 1}, {"notice": "other"}, {"gap_id": 0}, {"gap_id": "1"}, {"reason": "other"},
                               {"started_at": ""}, {"ended_at": None}, {"supervisor_actor_id": True}))):
                assert not is_supervisor_message(SimpleNamespace(**{**fields, **change})), change


async def damage(session, stored, column="values"):
    """The stored note gets this text, as a damaged database or an edit by hand can leave it."""
    async with session.begin() as db:
        await db.execute(text(f'UPDATE host_monitoring_readings SET "{column}" = CAST(:stored AS TEXT)'), {"stored": stored})


async def note(session):
    return (await rows(session, HostReading))[0]


def readable(**change):
    values = {"boot_id": str(uuid4()), "boot": 1, "awake": 1, "earlier": 0, **change}
    return json.dumps(values)


DAMAGED = {
    "no values": (None,), "an empty object": ("{}",), "not an object": ("[1]",), "not JSON": ("private",), "not UTF-8": (b"\xff",),
    "a wrong boot ID": (readable(boot_id="private"),), "a negative number": (readable(boot=-1),),
    "not a number": (readable(earlier=float("nan")),), "no time": ("private", "observed_at"),
    "a time with a zone": ("2026-12-31 08:00:00+00:00", "observed_at"), "nested too deeply": ("[" * 100_000,),
}


@pytest.mark.parametrize("blind", [False, True], ids=["boot ID read", "boot ID missing at first"])
@pytest.mark.parametrize("damaged", DAMAGED.values(), ids=DAMAGED)
async def test_a_damaged_note_is_replaced_and_no_outage_is_guessed(away_db, host, caplog, damaged, blind):
    session, _ = away_db
    await run(session, host)
    await damage(session, *damaged)
    host.restart(HOUR)
    controller = TimeAway(session, host)
    if blind:  # nothing is parsed or written until the boot ID can be read
        host.unread = True
        for _ in range(2):
            await controller.check()
        assert [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING] == []
        host.unread = False
    await controller.check()
    assert (await note(session)).values["boot_id"] == str(host.now.boot_id)
    assert await rows(session, HostGap) == []
    host.sleep(HOUR)
    await controller.check()
    assert [gap.kind for gap in await rows(session, HostGap)] == ["sleep"]
    assert [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING] == [
        "host_time_away_note_unreadable"]
    assert "private" not in caplog.text


@pytest.mark.parametrize(("restarts", "up", "answered", "earlier", "due"), [
    ([HOUR], 0, False, 8580, [24 * HOUR]),
    ([HOUR, 10 * HOUR], 0, False, 44580, [14 * HOUR, 24 * HOUR]),
    ([HOUR], 5 * HOUR, False, 0, [24 * HOUR - 9420]),
    ([HOUR], 0, True, 0, []),
], ids=["one open team", "two open teams", "a boot longer than the stored value", "no open team"])
async def test_the_24_hours_go_on_after_a_damaged_note(away_db, host, restarts, up, answered, earlier, due):
    session, _ = away_db
    for seconds in restarts:  # one more team before each restart
        await add_team(session, 6, autonomy=True)
        await run(session, host)
        host.restart(seconds)
        await run(session, host)
    if answered:
        async with session.begin() as db:
            await db.execute(update(HostGapTeam).values(started_at=host.now.wall))
    host.run(up)
    await damage(session, "{}")
    controller = TimeAway(session, host)
    await controller.check()
    assert (await note(session)).values["earlier"] == earlier

    passed = 0
    for told, at in enumerate(due):  # each reminder after the rest of its time
        for seconds, expected in ((at - 1, told), (at, told + 1)):
            host.run(seconds - passed)
            passed = seconds
            await controller.check()
            assert len(await reminders(session)) == expected
    host.run(24 * HOUR)
    await controller.check()
    assert len(await reminders(session)) == len(due)  # and each only once


async def test_postgresql_reads_the_plain_columns(away_db, host, monkeypatch, caplog):
    """PostgreSQL has no cast from JSON or a time to bytes, and it checks both itself. No server runs here."""
    statement = select(*module._note_columns("postgresql")).compile(dialect=postgresql.dialect())
    assert "CAST" not in str(statement)
    session, _ = away_db
    await run(session, host)
    columns = module._note_columns
    monkeypatch.setattr(module, "_note_columns", lambda _: columns("postgresql"))  # finished values, not bytes
    host.restart(HOUR)
    await run(session, host)
    assert [gap.kind for gap in await rows(session, HostGap)] == ["computer"]
    assert "host_time_away_note_unreadable" not in caplog.text
    await damage(session, "{}")
    await TimeAway(session, host).check()
    assert "host_time_away_note_unreadable" in caplog.text


async def test_a_team_keeps_only_the_inbox_reads_of_its_own_members(away_db, host):
    session, _ = away_db
    teams = [await add_team(session, 6), await add_team(session, 6)]
    slots = [slot for team in teams for slot in (team.leader, team.builder)]
    for slot in slots:
        await answer(session, slot, host.now.wall)
    async with session.begin() as db:  # an agent outside every team
        db.add(MailTeamMember(identity_key="repo:r", repo_id="r", repo_path="/r", repo_name="r", display_name="A",
                              last_inbox_checked_at=host.now.wall))
    await run(session, host)
    host.restart(HOUR)
    controller = await run(session, host)

    async with session() as db:
        own = {slot: str(member) for member, slot in await db.execute(
            select(MailTeamMember.id, MailTeamMember.team_slot_id))}
    assert [set(row.seen["inbox"]) for row in await rows(session, HostGapTeam, HostGapTeam.preset_id)] == [
        {own[team.leader], own[team.builder]} for team in teams]

    async with session.begin() as db:  # connected again, but no inbox was read since the restart
        for slot in slots:
            member = await db.scalar(select(MailTeamMember).where(MailTeamMember.team_slot_id == slot))
            db.add(MailAgentSession(
                member_id=member.id, provider="claude-code", source="mcp", session_key=uuid4().hex, pid=os.getpid(),
                team_preset_id=member.team_preset_id, team_slot_id=slot, last_seen_at=datetime.utcnow()))
    await controller.check()
    assert await started(session) == [None, None]
    async with session.begin() as db:  # one new read each is all that was missing
        await db.execute(update(MailTeamMember).values(last_inbox_checked_at=datetime.utcnow()))
    await controller.check()
    assert None not in await started(session)


@pytest.mark.parametrize("earlier", [False, True], ids=["by this controller", "by an earlier controller"])
async def test_the_mark_of_a_missing_boot_id_goes_with_the_first_check_that_has_it(away_db, host, earlier):
    session, _ = away_db
    await add_team(session, 6)
    await run(session, host)
    stored = await note(session)
    host.run(30)
    await TimeAway(session, host).check()  # a start without an outage changes nothing
    assert (await note(session)).values == stored.values and (await note(session)).observed_at == stored.observed_at
    host.unread = True
    controller = TimeAway(session, host)
    for _ in range(3):
        await controller.check()
        host.run(30)
    assert "unknown" in (await note(session)).values
    host.unread = False
    controller = TimeAway(session, host) if earlier else controller
    await controller.check()
    host.run(300)  # the controller ends at once and is away
    await TimeAway(session, host).check()
    assert [(gap.kind, gap.ended_at - gap.started_at) for gap in await rows(session, HostGap)] == [
        ("controller", timedelta(seconds=300))]
    assert len(await rows(session, MailMessage)) == 1


async def add_end_times(session, now):
    """Open work of a team at ``now``: each row is named after what a gap that begins now must do with it."""
    team = await add_team(session, work="dispatched")
    revisions = {  # name: status, seconds left, acknowledged
        "proposed": ("proposed", 1800, False), "approved": ("approved", 3600, False),
        "ended": ("proposed", -1, False), "ended, still approved": ("approved", -1, False),
        "in doubt": ("approved", 45, False),  # the clocks are noted every 30 seconds, so it can have ended before
        "acknowledged": ("active", 1800, True), "rejected": ("rejected", 1800, False)}
    handoffs = {"queued": ("queued", 600), "queue ended": ("queued", -1), "pending": ("pending", None)}
    async with session.begin() as db:
        item = await db.scalar(select(GithubWorkItem))
        for number, (name, (status, left, acknowledged)) in enumerate(revisions.items(), 1):
            db.add(revision_row(item, number, name, status=status, expires_at=now + timedelta(seconds=left),
                                acknowledged_at=now if acknowledged else None))
        for number, (name, (state, left)) in enumerate(handoffs.items(), 2):
            db.add(GithubWorkItem(
                scope_id=item.scope_id, issue_number=number, issue_title=name, issue_url="u", github_updated_at=now,
                dispatch_status="dispatched", owner_slot_id=team.builder, handoff_state=state,
                handoff_target_slot_id=team.leader,
                handoff_expires_at=None if left is None else now + timedelta(seconds=left)))
    return item


def revision_row(item, number, name, **fields):
    return GithubAttemptScopeRevision(**{
        "work_item_id": item.id, "dispatch_nonce": "n", "revision": number, "owner_slot_id": item.owner_slot_id,
        "owner_member_id": 1, "phase": "implementation", "execution_target": "workspace", "summary": name,
        "allowed_paths": [], "allowed_actions": [], "allowed_commands": [], "prohibited_actions": [],
        "tool_fallbacks": {}, "baseline_head_sha": "a", "baseline_tree_sha": "b", "originating_escalation_reason": "",
        "expected_workspace_id": 1, "expected_lease_token_hash": "h", "max_failed_heads": 1, **fields})


async def end_times_of(session):
    return {row.summary: row.expires_at for row in await rows(session, GithubAttemptScopeRevision)} | {
        row.issue_title: row.handoff_expires_at for row in await rows(session, GithubWorkItem)}


@pytest.mark.parametrize(("outage", "new_controller", "reason"), OUTAGES.values(), ids=OUTAGES)
async def test_open_end_times_get_the_time_of_the_gap_once(away_db, host, monkeypatch, outage, new_controller, reason):
    session, _ = away_db
    controller = await run(session, host)
    await add_end_times(session, host.now.wall)
    before = await end_times_of(session)
    outage(host)
    if new_controller:
        controller = TimeAway(session, host)
    with monkeypatch.context() as patch:  # the controller ends in the middle: after the change, before the commit
        stores_fail(patch)
        await controller.check()
    assert await end_times_of(session) == before
    for _ in range(2):
        await TimeAway(session, host).check()
    [gap] = await rows(session, HostGap)
    assert gap.start_proven is True
    assert await end_times_of(session) == before | {
        name: before[name] + timedelta(hours=13) for name in ("proposed", "approved", "queued")}
    assert (gap.kind, gap.ended_at - gap.started_at) == (reason, timedelta(hours=13))


@pytest.mark.parametrize(("sleep", "clock", "longer"), [
    (HOUR, 0, {"proposed", "approved", "queued"}),
    (HOUR, -HOUR, {"proposed", "queued"}), (180, -600, {"proposed", "queued"})],  # "approved" can be a new one then
    ids=["clock right", "clock an hour back", "clock back by more than the sleep"])
async def test_an_end_time_that_is_set_after_the_wake_gets_nothing(away_db, host, sleep, clock, longer):
    session, _ = away_db
    controller = await run(session, host)
    item = await add_end_times(session, host.now.wall)
    host.sleep(sleep)
    host.set_clock(clock)
    async with session.begin() as db:  # the reader has not noticed the sleep yet
        db.add(revision_row(item, 20, "new", status="proposed", expires_at=host.now.wall + timedelta(hours=1)))
        db.add(GithubWorkItem(
            scope_id=item.scope_id, issue_number=20, issue_title="new queue", issue_url="u",
            github_updated_at=host.now.wall, dispatch_status="dispatched", handoff_state="queued",
            handoff_expires_at=host.now.wall + timedelta(minutes=30)))
    before = await end_times_of(session)
    host.run(20)
    await controller.check()
    after = await end_times_of(session)
    assert {name for name in after if after[name] != before[name]} == longer


@pytest.mark.parametrize("kind", ["sleep", "computer"])
async def test_a_gap_with_an_unknown_start_opens_nothing_again(away_db, host, monkeypatch, kind):
    """A controller ran without the boot ID. The next one knows how long the outage was, and not when it began."""
    session, _ = away_db
    await run(session, host)
    host.unread = True
    blind = TimeAway(session, host)
    for _ in range(2):
        await blind.check()
    if kind == "sleep":
        host.sleep(13 * HOUR)
    item = await add_end_times(session, host.now.wall)  # after the sleep, or before the restart
    host.run(2 * HOUR)  # each of them ends now
    async with session.begin() as db:  # this one is still open at the next start
        db.add(revision_row(item, 20, "new", status="approved", expires_at=host.now.wall + timedelta(minutes=30)))
    before, host.unread = await end_times_of(session), False
    if kind == "computer":
        host.restart(10 * HOUR)
    controller = TimeAway(session, host)
    with monkeypatch.context() as patch:
        stores_fail(patch)
        await controller.check()
    assert not await rows(session, HostGap)
    assert controller.gap_waits()
    await controller.check()
    assert [gap.kind for gap in await rows(session, HostGap)] == [kind]
    assert await end_times_of(session) == before


@pytest.mark.parametrize("fails", [False, True], ids=["not noticed yet", "not stored"])
async def test_nothing_past_its_end_is_decided_while_a_gap_waits(away_db, host, monkeypatch, fails):
    session, _ = away_db
    controller = await run(session, host)
    monkeypatch.setattr(end_times, "reader", controller)
    host.sleep(13 * HOUR)
    if fails:
        stores_fail(monkeypatch)
        for _ in range(60):  # longer than each other wait after a gap
            await controller.check()
            host.run(30)
        assert not await end_times.all_stored()
    now = host.now.wall
    assert not end_times.ended(now + timedelta(seconds=1), now) and not end_times.ended(None, now)
    with pytest.raises(HTTPException) as refused:
        end_times.ended(now, now)
    assert (refused.value.status_code, refused.value.detail, refused.value.headers) == (
        503, "database_busy", {"Retry-After": "1"})
    monkeypatch.undo()
    monkeypatch.setattr(end_times, "reader", controller)
    assert await end_times.all_stored()
    assert end_times.ended(now, now) and len(await rows(session, HostGap)) == 1


async def test_checks_at_the_same_time_store_one_gap(away_db, host, monkeypatch):
    session, _ = away_db
    await add_team(session, 6)
    await run(session, host)
    async with TimeAway(session, host).running():
        host.sleep(13 * HOUR)
        assert await asyncio.gather(*(end_times.all_stored() for _ in range(3))) == [True] * 3
        host.sleep(13 * HOUR)
        monkeypatch.setattr(end_times, "STORE_SECONDS", 0.05)
        async with end_times.reader._lock:  # the store cannot go on, and the pass does not wait for it
            assert not await end_times.all_stored()
    assert not end_times.gap_waits()
    assert len(await rows(session, HostGap)) == len(await rows(session, MailMessage)) == 2


async def test_no_gap_waits_without_the_boot_id(away_db, host):
    session, _ = away_db
    await run(session, host)
    host.unread = True
    controller = TimeAway(session, host)
    await controller.check()
    host.sleep(13 * HOUR)
    for _ in range(2):
        assert not controller.gap_waits()
        await controller.check()


@pytest.mark.parametrize("outage, fail", [(False, False), (True, False), (False, True)])
async def test_host_hold_credits_only_live_remaining_time_once(away_db, host, monkeypatch, outage, fail):
    from app.services.github_dispatch_service import github_dispatch_service

    session, _ = away_db
    held = True
    monkeypatch.setattr(github_dispatch_service, "_host_wait_reason", lambda **_: "queued_low_disk" if held else None)
    controller = await run(session, host)
    item = await add_end_times(session, host.now.wall)
    before = await end_times_of(session)
    host.run(10)
    async with session.begin() as db:
        db.add(revision_row(item, 20, "new", status="proposed", expires_at=host.now.wall + timedelta(hours=1)))
    new = (await end_times_of(session))["new"]
    host.run(20)
    if fail:
        with monkeypatch.context() as patch:
            stores_fail(patch)
            await controller.check()
        assert (await end_times_of(session))["approved"] == before["approved"]
    await controller.check()
    if outage:
        host.sleep(600)
        await controller.check()
    held = False
    await controller.check()
    await controller.check()
    after = await end_times_of(session)
    credit = timedelta(seconds=30 + (600 if outage else 0))
    for key in ("proposed", "approved", "queued"):
        assert after[key] == before[key] + credit
    for key in ("ended", "ended, still approved", "queue ended", "acknowledged", "rejected", "pending"):
        assert after[key] == before[key]
    assert after["in doubt"] == before["in doubt"] + timedelta(seconds=30)
    assert after["new"] == new + timedelta(seconds=20 + (600 if outage else 0))


async def test_host_deadlines_wait_for_unstored_credit_and_do_not_repeat_it(away_db, host, monkeypatch):
    from app.services.github_dispatch_service import github_dispatch_service

    session, _ = away_db
    monkeypatch.setattr(github_dispatch_service, "_host_wait_reason", lambda **_: "queued_low_disk")
    controller = await run(session, host)
    monkeypatch.setattr(end_times, "reader", controller)
    await add_end_times(session, host.now.wall)
    before = await end_times_of(session)
    previous = host.now
    host.run(30)
    with monkeypatch.context() as patch:
        stores_fail(patch)
        await controller.check()
        assert not await end_times.all_stored(host_credit=True)
        assert end_times.ended(previous.wall - timedelta(seconds=1), host.now.wall)
        with pytest.raises(HTTPException, match="database_busy"):
            end_times.ended(previous.wall + timedelta(seconds=10), host.now.wall)
    await controller.check()
    assert (await end_times_of(session))["approved"] == before["approved"] + timedelta(seconds=30)
    controller._host_pending.append((previous, host.now))  # retry after the commit succeeded but its result was lost
    await controller.check()
    assert (await end_times_of(session))["approved"] == before["approved"] + timedelta(seconds=30)


async def test_the_report_says_which_teams_still_need_a_start(away_db, host):
    """The rule of the 24-hour reminder: automatic work is on, or there is open work now (#3454)."""
    session, _ = away_db
    cases = {  # team: (its setup, its Leader answered, needs_start)
        "started": ({"autonomy": True}, True, False), "automatic work": ({"autonomy": True}, False, True),
        "open work": ({"work": "dispatched"}, False, True), "work is done": ({"work": "merged"}, False, False),
        "not in use": ({}, False, False),
    }
    teams = {name: await add_team(session, **setup) for name, (setup, _, _) in cases.items()}
    await run(session, host)
    host.restart(HOUR)
    controller = await run(session, host)
    for name, (_, answered, _) in cases.items():
        if answered:
            await answer(session, teams[name].leader, host.now.wall)
    await controller.check()
    async with session() as db:
        report = await get_host_report(Response(), db)
    assert {row["preset_id"]: row["needs_start"] for row in report["gap_teams"]} == {
        teams[name].id: needed for name, (_, _, needed) in cases.items()}
