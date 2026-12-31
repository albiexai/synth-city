"""The time in which the factory was away: found, recorded, and told to the Supervisor of each team (#3448).

The controller notes the clocks of the computer all the time. A gap between two notes is measured with the boot ID and
a clock that also runs during sleep and that nobody can set. So a changed wall clock makes no gap.

A virtual machine that its host pauses may count that time on no clock. Such a pause is not found.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from itertools import groupby
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import LargeBinary, cast, func, select, update

from app.database import AsyncSessionLocal
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, GithubWorkItem, HostGap, HostGapTeam, HostReading,
    MailAgentSession, MailMessage, MailTeamMember, TeamGithubScope,
)
from app.services import end_times
from app.services.host_sign_of_life import progress as loop_progress
from app.services.agent_mail_service import agent_mail_service
from app.services.github_approval_service import _LIVE_ATTEMPT_STATUSES
from app.services.host_monitoring_storage import CLOCKS_KIND
from app.services.instance_identity import read_factory_instance_id

logger = logging.getLogger(__name__)

BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
SOURCE_KEY = "controller"
INTERVAL_SECONDS = 30.0
RECORD_SECONDS = 120  # a normal restart of the controller is shorter
TELL_SECONDS = 300
REMIND_SECONDS = 24 * 3600
TIMER_GRACE_SECONDS = 15 * 60
DOUBT_SECONDS = 2 * INTERVAL_SECONDS  # a gap begins and ends that close to a check, at most
SUBJECT = "Time away"
_WORDS = {"computer": "The computer of the factory restarted.", "sleep": "The computer of the factory slept.",
          "controller": "The controller of the factory did not run."}


class Clocks(NamedTuple):
    boot_id: UUID | None  # None when it could not be read
    boot: float  # seconds since the boot, with sleep
    awake: float  # the same without sleep
    wall: datetime


class Gap(NamedTuple):
    reason: str
    before: Clocks
    after: Clocks
    seconds: float
    start_proven: bool = True

    @property
    def told(self) -> bool:
        return self.reason == "computer" or self.seconds >= TELL_SECONDS


def read_clocks() -> Clocks:
    """The clocks need no file, so only the boot ID can be missing. Another system than Linux never has one."""
    try:
        boot_id = UUID(BOOT_ID.read_text().strip())
    except (OSError, ValueError):
        boot_id = None
    return Clocks(boot_id, time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC)),
                  time.clock_gettime(time.CLOCK_MONOTONIC), datetime.utcnow())


def find_gap(before: Clocks, after: Clocks, unknown: bool = False) -> Gap | None:
    """``unknown``: a controller ran between the two for an unknown time. Then only sleep and a restart are proven."""
    if before.boot_id != after.boot_id:
        # The two boots share only the wall clock. The factory was at least away until this boot.
        return Gap("computer", before, after, max((after.wall - before.wall).total_seconds(), after.boot),
                   not unknown)
    away = after.boot - before.boot
    jump = (after.wall - before.wall).total_seconds() - away
    if jump >= TELL_SECONDS:
        logger.warning("The wall clock jumped forward by %.0f seconds. This is not recorded as time away.", jump)
    slept = away - (after.awake - before.awake)
    if unknown:
        away = slept
    if away < RECORD_SECONDS:
        return None
    return Gap("sleep" if slept * 2 >= away else "controller", before, after, away, not unknown)


def _note_columns(dialect: str) -> list:
    """SQLite can hold damaged text, so there the columns are read as bytes, which cannot fail. PostgreSQL checks
    JSON and times itself, and has no cast from them to bytes."""
    columns = [HostReading.values, HostReading.observed_at]
    return [cast(column, LargeBinary) for column in columns] if dialect == "sqlite" else columns


def _read_note(values, observed_at) -> tuple[dict, Clocks] | None:
    """The values and the clocks of the stored note, or None when it cannot be read. Takes bytes or finished values."""
    try:
        if isinstance(values, bytes):
            values = json.loads(values)
        if isinstance(observed_at, bytes):
            observed_at = datetime.fromisoformat(observed_at.decode())
        before = Clocks(UUID(values["boot_id"]), float(values["boot"]), float(values["awake"]), observed_at)
        values["earlier"] = float(values["earlier"])
    except (AttributeError, KeyError, OverflowError, RecursionError, TypeError, ValueError):
        return None
    numbers = before.boot, before.awake, values["earlier"]
    if before.wall.tzinfo or not all(0 <= number < math.inf for number in numbers):
        return None  # a time with a zone cannot be subtracted from the time of a check
    return values, before


async def teams_in_use(db, preset_ids) -> dict[int, set]:
    """Those of these teams that are in use, each with the slots that own its open work.

    In use: automatic work is on, or there is open work now. The reminder and the report use this one rule.
    """
    found = {preset: set() for preset in await db.scalars(select(AgentTeamPreset.id).where(
        AgentTeamPreset.id.in_(preset_ids), AgentTeamPreset.autonomy_enabled.is_(True)))}
    for preset, owner in await db.execute(select(TeamGithubScope.preset_id, GithubWorkItem.owner_slot_id).join(
            GithubWorkItem, GithubWorkItem.scope_id == TeamGithubScope.id).where(
            TeamGithubScope.preset_id.in_(preset_ids), GithubWorkItem.dispatch_status.in_(_LIVE_ATTEMPT_STATUSES))):
        found.setdefault(preset, set()).add(owner)
    return found


class TimeAway:
    def __init__(self, sessions, clocks=read_clocks) -> None:
        self._sessions, self._clocks = sessions, clocks
        self._first: Clocks | None = None  # of this controller, until it is compared with the stored note
        self._last: Clocks | None = None
        self._found = None  # what this controller found at its start: the note, inbox reads and Mail sessions
        self._marked = False  # the stored note has the mark "unknown"
        self._earlier = 0.0  # The counter of elapsed seconds is this plus the seconds since the boot.
        self._unstored: list[Gap] = []
        self._lock = asyncio.Lock()
        self._timer_until = 0.0
        self._team_timer_until: dict[int, float] = {}
        self._waiting_teams: set[int] = set()
        self._host_open: Clocks | None = None
        self._host_intervals: list[tuple[Clocks, Clocks]] = []
        self._host_pending: list[tuple[Clocks, Clocks]] = []

    def timers_wait(self, preset_id: int) -> bool:
        """The scheduler can wake from sleep before the clock reader. Check the clocks here too."""
        if self._last is None:
            return False  # The test instance has no running clock reader.
        now = self._clocks()
        if now.boot - self._last.boot >= RECORD_SECONDS:
            return True
        if self._first is not None and (now.boot_id is not None or self._timer_until
                                        or preset_id in self._team_timer_until):
            return True  # Comparison is open; preserve any known saved grace.
        if any(gap.reason == "computer" or now.boot < gap.after.boot + TIMER_GRACE_SECONDS
               for gap in self._unstored):
            return True  # The reader is storing a known gap, or must try the write again.
        elapsed = self._earlier + now.boot
        return (preset_id in self._waiting_teams
                or elapsed < max(self._timer_until, self._team_timer_until.get(preset_id, 0.0)))

    def _restore_timer_grace(self, values: dict, now: Clocks) -> None:
        """Restore only valid, unexpired deadlines from this boot's clock note."""
        self._timer_until, self._team_timer_until = 0.0, {}
        elapsed = self._earlier + now.boot
        grace = values.get("timer_grace")
        if not isinstance(grace, dict):
            return

        def valid(value):
            return type(value) in (float, int) and elapsed < value <= elapsed + TIMER_GRACE_SECONDS

        until = grace.get("all")
        if valid(until):
            self._timer_until = until
        teams = grace.get("teams")
        if isinstance(teams, dict):
            self._team_timer_until = {int(key): value for key, value in teams.items()
                                      if isinstance(key, str) and key.isascii() and key.isdecimal()
                                      and len(key) <= 19 and valid(value)}

    @staticmethod
    async def _unstarted_teams(db, factory_id: UUID) -> set[int]:
        return set(await db.scalars(select(HostGapTeam.preset_id).join(HostGap, HostGap.id == HostGapTeam.gap_id)
                      .where(HostGap.factory_id == factory_id, HostGapTeam.started_at.is_(None)).distinct()))

    def gap_waits(self) -> bool:
        """A gap is seen or possible and not stored yet. Never without a boot ID, because then none can be stored."""
        clocks, last = self._clocks(), self._last
        if last is None or (last.boot_id or clocks.boot_id) is None:
            return False
        return self._first is not None or bool(self._unstored) or clocks.boot - last.boot >= RECORD_SECONDS

    def observe_host_hold(self, held: bool, now: Clocks | None = None) -> None:
        now = now or self._clocks()
        if self._host_open is None and held:
            self._host_open = now
        elif self._host_open is not None and not held:
            self._host_intervals.append((self._host_open, now))
            self._host_open = None

    def host_floor(self) -> datetime | None:
        starts = [start.wall for start, _ in self._host_pending + self._host_intervals]
        if self._host_open is not None:
            starts.append(self._host_open.wall)
        return min(starts, default=None)

    def host_credit_pending(self) -> bool:
        return bool(self._host_pending or self._host_intervals)

    def _prove_host_intervals(self, now: Clocks) -> None:
        if self._host_open is not None:
            self._host_intervals.append((self._host_open, now))
            self._host_open = now
        last = self._last
        # All of a gap is handled by the gap transaction. Do not also credit any of that check's host time.
        if last is not None and last.boot_id is not None and last.boot_id == now.boot_id:
            boot, awake = now.boot - last.boot, now.awake - last.awake
            wall = (now.wall - last.wall).total_seconds()
            if 0 < boot < RECORD_SECONDS and abs(boot - awake) < 0.1 and abs(wall - awake) < 0.1:
                for start, end in self._host_intervals:
                    if not (last.boot <= start.boot < end.boot <= now.boot and last.wall <= start.wall < end.wall <= now.wall):
                        continue
                    self._host_pending.append((start, end))
        self._host_intervals.clear()

    async def check(self) -> None:
        """Note the clocks and store each gap once. A failure is logged, and the next check stores what is missing."""
        async with self._lock:  # a pass can ask for a check while the reader makes one
            await self._check()

    async def _check(self) -> None:
        from app.services.github_dispatch_service import github_dispatch_service

        # Guard reads record transitions; the clock pass also samples memory when dispatch is idle.
        held = bool(github_dispatch_service._host_wait_reason(observe=False))
        now = self._clocks()
        self.observe_host_hold(held, now)
        self._prove_host_intervals(now)
        if self._last is None:
            self._first = now
        else:  # the boot ID cannot change while this controller runs
            now = now._replace(boot_id=self._last.boot_id or now.boot_id)
            if gap := find_gap(self._last._replace(boot_id=now.boot_id), now):
                self._unstored.append(gap)
        self._last = now
        try:
            await self._store(now)
        except Exception:
            logger.exception("host_time_away_not_stored")

    async def _store(self, now: Clocks) -> None:
        async with self._sessions() as db:
            factory_id = await read_factory_instance_id(db)
            note = (HostReading.factory_id == factory_id, HostReading.kind == CLOCKS_KIND)
            if self._first is not None:
                if self._found is None:  # before anybody can answer
                    row = (await db.execute(select(*_note_columns(db.get_bind().dialect.name)).where(*note))).first()
                    self._found = (row is not None, row and _read_note(*row), *await self._answers_until_now(db))
                    self._marked = bool(self._found[1]) and "unknown" in self._found[1][0]
                stored, last_note = self._found[:2]
                # Read durable waiting teams even if the boot ID cannot be read.
                self._waiting_teams = await self._unstarted_teams(db, factory_id)
                if now.boot_id is None:  # Compare later. The next controller must know that this one ran.
                    if last_note:
                        values, before = last_note
                        self._earlier = values["earlier"]
                        self._restore_timer_grace(values, before)  # Only grace known at the saved note.
                    if last_note and now is not self._first:
                        await db.commit()
                        await db.execute(update(HostReading).where(*note).values(
                            values={**last_note[0], "unknown": True}))
                        await db.commit()
                        self._marked = True
                    return
                damaged = stored and not last_note
                if last_note:
                    values, before = last_note
                    self._earlier = values["earlier"]
                    if before.boot_id == now.boot_id:
                        self._restore_timer_grace(values, now)
                    if gap := find_gap(before, self._first._replace(boot_id=now.boot_id), "unknown" in values):
                        self._unstored.insert(0, gap)
                        if gap.reason == "computer":
                            self._earlier += before.boot + gap.seconds - gap.after.boot
                elif damaged:  # No outage is guessed from it, and a new note takes its place now (#3646).
                    # The counter goes on from the newest open team: a reminder can be late, never early or lost.
                    newest = await db.scalar(select(func.max(HostGapTeam.elapsed))
                                             .join(HostGap, HostGap.id == HostGapTeam.gap_id)
                                             .where(HostGap.factory_id == factory_id, HostGapTeam.started_at.is_(None)))
                    self._earlier = max(0.0, (newest or 0.0) - now.boot)
                    logger.warning("host_time_away_note_unreadable")  # never its content
                self._first = None
                if not (self._unstored or damaged or self._marked):  # a new note removes the mark at once (#3659)
                    return  # a start without a gap changes nothing in the database (T-G2)
            row = last_credit = None
            if self._host_pending:
                row = (await db.execute(select(*_note_columns(db.get_bind().dialect.name)).where(*note))).first()
                last_credit = row and _read_note(*row)
            await db.commit()  # SQLite does not wait for a busy database when a transaction reads and then writes
            if row is None or last_credit:
                # The note and credits commit together. On ambiguous commit/replay, grant nothing before the note.
                stored_clock = last_credit[1] if last_credit else None
                for start, end in self._host_pending:
                    if stored_clock is None or (start.boot_id == stored_clock.boot_id and start.boot >= stored_clock.boot):
                        lost = min(end.wall - start.wall, timedelta(seconds=end.awake - start.awake))
                        await end_times.credit_open_end_times(db, start.wall, end.wall, lost, during_hold=True)
            elapsed = self._earlier + now.boot
            timer_until = self._timer_until
            team_until = {team: until for team, until in self._team_timer_until.items() if until > elapsed}
            for gap in self._unstored:
                if gap.reason == "computer":
                    timer_until, team_until = 0.0, {}
                else:
                    timer_until = max(timer_until, self._earlier + gap.after.boot + TIMER_GRACE_SECONDS)
                await self._record(db, factory_id, gap)
            waiting, started = await self._follow_teams(db, factory_id, now)
            team_until.update({team: elapsed + TIMER_GRACE_SECONDS for team in started})
            values = {"boot_id": str(now.boot_id), "boot": now.boot, "awake": now.awake, "earlier": self._earlier}
            if timer_until > elapsed or team_until:
                values["timer_grace"] = {"all": timer_until, "teams": {str(team): until for team, until in team_until.items()}}
            if not (await db.execute(update(HostReading).where(*note).values(
                    values=values, observed_at=now.wall))).rowcount:
                db.add(HostReading(factory_id=factory_id, source_key=SOURCE_KEY, kind=CLOCKS_KIND,
                                   observed_at=now.wall, values=values))
            await db.commit()
            self._timer_until, self._team_timer_until = timer_until, team_until
            self._waiting_teams = waiting
        self._unstored = []
        self._host_pending.clear()

    @staticmethod
    async def _answers_until_now(db) -> tuple[list, list]:
        inbox = (await db.execute(select(
            AgentTeamSlot.preset_id, MailTeamMember.id, MailTeamMember.last_inbox_checked_at,
        ).join(AgentTeamSlot, AgentTeamSlot.id == MailTeamMember.team_slot_id))).all()
        sessions = (await db.execute(select(AgentTeamSlot.preset_id, MailAgentSession.id, MailAgentSession.last_seen_at)
                    .join(AgentTeamSlot, AgentTeamSlot.id == MailAgentSession.team_slot_id)
                    .where(MailAgentSession.source == "mcp", MailAgentSession.closed_at.is_(None)))).all()
        return inbox, sessions

    async def _record(self, db, factory_id: UUID, gap: Gap) -> None:
        row = HostGap(factory_id=factory_id, kind=gap.reason, ended_at=gap.after.wall,
                      started_at=gap.after.wall - timedelta(seconds=gap.seconds), boot_id=self._last.boot_id,
                      previous_boot_id=gap.before.boot_id or self._last.boot_id, start_proven=gap.start_proven)
        db.add(row)
        await db.flush()
        await self._add_to_end_times(db, gap)
        *_, inbox, sessions = self._found
        for team in (await db.scalars(select(AgentTeamPreset).order_by(AgentTeamPreset.id))).all():
            if gap.reason == "computer":  # sleep and a stop of the controller end no agent
                reads = {str(member): str(read) for preset, member, read in inbox if preset == team.id}
                signs = {str(session): str(sign) for preset, session, sign in sessions if preset == team.id}
                db.add(HostGapTeam(gap_id=row.id, preset_id=team.id, elapsed=self._earlier + gap.after.boot,
                                   seen={"inbox": reads, "sessions": signs}))
            if gap.told:
                self._tell(db, "host_time_away", row, team)
        await db.flush()  # _follow_teams must see this restart: an answer from before it does not count

    @staticmethod
    async def _add_to_end_times(db, gap: Gap) -> None:
        """Open end times get the gap in the transaction that stores it, so only once. In doubt they get nothing:
        when one can have ended before the gap, or can have been set after it, while nobody had noticed the gap."""
        if not gap.start_proven:
            return
        lost = timedelta(seconds=gap.seconds)
        doubt = timedelta(seconds=DOUBT_SECONDS)
        began = max(gap.before.wall, gap.after.wall - lost) + doubt
        newest = min(gap.before.wall, gap.after.wall - doubt)  # the wall clock can have gone back at the wake
        await end_times.credit_open_end_times(db, began, newest, lost)

    async def _follow_teams(self, db, factory_id: UUID, now: Clocks) -> tuple[set[int], set[int]]:
        """Note which teams are started after a restart of the computer. After 24 hours, remind once of the others."""
        waiting = (await db.execute(
            select(HostGapTeam, HostGap, AgentTeamPreset).join(HostGap, HostGap.id == HostGapTeam.gap_id)
            .join(AgentTeamPreset, AgentTeamPreset.id == HostGapTeam.preset_id)
            .where(HostGap.factory_id == factory_id, HostGapTeam.started_at.is_(None))
            .order_by(HostGapTeam.preset_id, HostGap.id))).all()
        waiting_ids, started_ids = {row.preset_id for row, _, _ in waiting}, set()
        for _, group in groupby(waiting, key=lambda entry: entry[2].id):
            rows = list(group)
            team = rows[0][2]
            in_use = await teams_in_use(db, [team.id])
            if await self._answers(db, team, in_use.get(team.id, set()), rows[-1][0].seen):
                for row, _, _ in rows:
                    row.started_at, row.seen = now.wall, {}
                started_ids.add(team.id)
                continue
            reminded = any(row.reminder == "sent" for row, _, _ in rows)
            for row, gap, _ in rows:
                if row.reminder is None and self._earlier + now.boot - row.elapsed >= REMIND_SECONDS:
                    needed = not reminded and team.id in in_use
                    reminded |= needed
                    sent = needed and self._tell(db, "host_team_not_started", gap, team)
                    row.reminder = "sent" if sent else "not_needed"
        return waiting_ids - started_ids, started_ids

    async def _answers(self, db, team: AgentTeamPreset, owners: set, seen: dict) -> bool:
        """The Leader and each owner of open work read their inbox since the restart, and their session is connected.

        Both must differ from what was ``seen`` at the restart: the wall clock can be set, so its order proves nothing.
        A connected session alone is not enough: its heartbeat also comes while the agent waits at a sign-in.
        """
        slots = set(await db.scalars(select(AgentTeamSlot.id).where(
            AgentTeamSlot.preset_id == team.id, AgentTeamSlot.enabled.is_(True))))
        if team.leader_slot_id not in slots:
            return False
        needed = {team.leader_slot_id, *(owners & slots)}
        now, answered = datetime.utcnow(), set()
        for session, member in await db.execute(select(MailAgentSession, MailTeamMember).join(
                MailTeamMember, MailTeamMember.id == MailAgentSession.member_id).where(
                MailTeamMember.team_slot_id.in_(needed), MailTeamMember.last_inbox_checked_at.is_not(None),
                MailAgentSession.team_slot_id == MailTeamMember.team_slot_id, MailAgentSession.source == "mcp",
                MailAgentSession.closed_at.is_(None))):
            if (seen["inbox"].get(str(member.id)) != str(member.last_inbox_checked_at)
                    and seen["sessions"].get(str(session.id)) != str(session.last_seen_at)
                    and agent_mail_service._effective_status(session, now) == "connected"):
                answered.add(session.team_slot_id)
        return needed <= answered

    @staticmethod
    def _tell(db, notice: str, gap: HostGap, team: AgentTeamPreset) -> bool:
        """Add the message to the Supervisor of the team. It names nothing of the host. False without a Supervisor."""
        if team.supervisor_actor_id is None:
            return False
        started, ended = (f"{value:%Y-%m-%d %H:%M} UTC" for value in (gap.started_at, gap.ended_at))
        body = f"{_WORDS[gap.kind]} The factory was away from {started} to {ended}. "
        if notice == "host_team_not_started":
            body += ("24 hours later the team is still not started: its Leader and each agent with open work must "
                     "answer. ")
        elif gap.kind == "computer":
            body += "The agents of the team ended with it. If the team is in use, start it again. "
        db.add(MailMessage(
            kind="message", sender_type="system", audience_type="team_preset", audience_id=str(team.id),
            subject=SUBJECT, body_markdown=f"{body}This notice grants no authority.",
            payload={"notice": notice, "gap_id": gap.id, "reason": gap.kind, "started_at": started, "ended_at": ended,
                     "supervisor_actor_id": team.supervisor_actor_id},
            delivery_key=f"{notice}:{gap.id}:team:{team.id}"))
        return True

    async def _run(self, ended: asyncio.Event) -> None:
        while True:
            try:
                await asyncio.wait_for(ended.wait(), INTERVAL_SECONDS)
                return
            except TimeoutError:
                await self.check()
                loop_progress.completed("time-away")

    @asynccontextmanager
    async def running(self):
        end_times.reader = self
        await self.check()  # before anything that uses the gap starts
        loop_progress.completed("time-away")
        ended = asyncio.Event()
        task = asyncio.create_task(self._run(ended), name="host-time-away")
        try:
            yield
        finally:
            ended.set()
            await asyncio.wait([task])  # not cancelled, so a write in progress ends
            async with self._lock:  # a check that a pass asked for ends too
                end_times.reader = None


time_away = TimeAway(AsyncSessionLocal)
