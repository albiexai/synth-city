"""Re-wake a member once when a delivered wake gets no activity (#1059).

A wake is "delivered" when the text reached the pane. That does not mean the member acted on it.
After a delay this service looks for activity since the wake. It wakes the member again, once, only
on positive evidence of no activity:

* Mail shows none: no receipt read or acked and no message sent since the wake; and
* the native state is known and shows none: the member is idle, and its last native event is from
  before the wake.

Anything else leaves the member alone. A member that is working, or finished a turn after the wake,
acted. Unknown native evidence (no observer for the provider, a stopped process, an idle state with
no timestamp) stays unknown: a member that acted must not be woken a second time on a guess. An
attempt with unknown evidence stays a candidate until it is too old.

MailAgentSession.last_seen_at is not evidence. Session sync and heartbeats refresh it for a member
that is doing nothing.

The same sweep sends the wakes that the cooldown of `auto_nudge_members` held back (#3192): one wake for
each delivered wake, after the cooldown, while Mail that asked for it is unread. It needs a known idle
state too. A member that must not be woken now stays a candidate, without an age limit. A wake that the
transport refused, or whose outcome is unknown, is not repeated.

A late wake that finds other input in the box is tried again when the box is free. Until then a sweep writes
nothing, and after the follow-up delay the Leader and the Supervisor get the silent-member notice (#3518).
"""
from __future__ import annotations

import asyncio
import logging
import weakref
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import and_, exists, func, insert, literal, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.config import settings
from app.models.database import (
    AgentTeamPreset, GithubWorkItem, MailMessage, MailReceipt, MailTeamMember, MailWakeAttempt, TeamGithubScope,
)
from app.models.schemas import MailMessageCreate
from app.services import unsent_prompt_service as unsent
from app.services.agent_mail_service import (
    AUTO_NUDGE_COOLDOWN_SECONDS, HELD_BACK_REASON, MailWakeError, agent_mail_service,
)
from app.services.agent_status_service import agent_status_service
from app.services.github_coordination_service import hold_code
from app.services.operations_health_service import record_uncovered_notice
from app.services.owner_observation_pause import blocking_observation_wait
from app.services.session_recovery import recover_session

logger = logging.getLogger(__name__)

# The wakes that tell a member to act: after a message, a decision, an approval or a direct request.
WAKE_SOURCES = ("auto_nudge", "external_delivery", "manual_operator", "manual_session")
REWAKE_SOURCE = "rewake"
# "unsent": the text was typed and stayed in the input box. It is never typed a second time.
TYPED_RESULTS = ("delivered", "unsent")
# "deferred": nothing was typed, because the box held other input. The member is still waiting.
WAITING_RESULTS = (*TYPED_RESULTS, "deferred")
NOTICE_KEY = "rewake-notice:{attempt_id}:{who}"
SUPERVISOR_NOTICE_SUBJECT = "Re-wake without activity"
# The work items a member can be working on. Same set the dispatch monitor treats as busy.
ACTIVE_ITEM_STATUSES = ("dispatched", "verifying")
# An older wake is history, not a member that is still waiting.
MAX_AGE_SECONDS = 3600
# A claim whose controller stopped before it started to send ends after this time.
HELD_CLAIM_SECONDS = 300


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class HeldBack:
    """The wakes that the cooldown held back after the member's last delivered wake. The first one names them."""
    id: int
    member_id: int
    last_id: int
    last_at: datetime
    receipts: tuple[int, ...]  # of the Mail that asked for a wake: other Mail never causes a late wake

    @property
    def reason(self) -> str:
        return f"held_back:{self.id}"

    @property
    def unread(self):
        return exists().where(MailReceipt.member_id == self.member_id, MailReceipt.id.in_(self.receipts),
                              MailReceipt.read_at.is_(None), MailReceipt.created_at >= self.last_at)


class WakeFollowupService:
    def __init__(self) -> None:
        self._locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

    def _sweep_lock(self) -> asyncio.Lock:
        """One lock per event loop. Every repository job sweeps all members, so sweeps must not overlap."""
        loop = asyncio.get_running_loop()
        lock = self._locks.get(loop)
        if lock is None:
            lock = self._locks[loop] = asyncio.Lock()
        return lock

    async def tick(self, db: AsyncSession, now: datetime | None = None) -> list[int]:
        """Re-wake the members that stayed silent. Returns their ids. Never raises."""
        try:
            async with self._sweep_lock():
                return await self._tick(db, _naive_utc(now) if now else datetime.utcnow())
        except Exception as caught_error:
            await recover_session(db, caught_error, discard=True)
            logger.exception("Wake follow-up failed")
            return []

    async def _tick(self, db: AsyncSession, now: datetime) -> list[int]:
        held = await self._held_back(db)
        # One sender for each member: a held-back wake replaces the re-wake of the same delivered wake.
        woken = await self._rewake(db, now, skip=set(held))
        for entry in held.values():
            if await self._send_held_back(db, entry, now):
                woken.append(entry.member_id)
        await self._notify_silent_rewakes(db, now)
        return woken

    @staticmethod
    async def _due_members(
        db: AsyncSession, attempts: dict[int, MailWakeAttempt], now: datetime,
    ) -> dict[int, MailTeamMember]:
        if not attempts:
            return {}
        # Read the policy columns directly so the delivery check sees changes made during a native read.
        rows = await db.execute(
            select(MailTeamMember, AgentTeamPreset.wake_followup_enabled, AgentTeamPreset.wake_followup_delay_seconds)
            .outerjoin(AgentTeamPreset, MailTeamMember.team_preset_id == AgentTeamPreset.id)
            .where(MailTeamMember.id.in_(attempts))
            .execution_options(populate_existing=True)
        )
        due = {}
        for member, team_enabled, team_delay in rows:
            enabled = settings.wake_followup_enabled if team_enabled is None else team_enabled
            delay = settings.wake_followup_delay_seconds if team_delay is None else team_delay
            if enabled and now - attempts[member.id].created_at >= timedelta(seconds=delay):
                due[member.id] = member
        return due

    @staticmethod
    async def _held_back(db: AsyncSession) -> dict[int, HeldBack]:
        """The open held-back wake of each member that has not read all the Mail that asked for one."""
        attempt, last = MailWakeAttempt, aliased(MailWakeAttempt)
        newest = select(attempt.member_id, func.max(attempt.id).label("last_id")).where(
            attempt.result.in_(TYPED_RESULTS), attempt.member_id.is_not(None),
        ).group_by(attempt.member_id).subquery()
        rows = await db.execute(select(
            attempt.id, attempt.member_id, last.id, last.created_at, attempt.reason_code, attempt.failure_code,
        ).where(
            last.id == newest.c.last_id, attempt.member_id == newest.c.member_id, attempt.id > last.id,
            attempt.source == "auto_nudge", attempt.reason_code.startswith(f"{HELD_BACK_REASON}:"),
        ).order_by(attempt.member_id, attempt.id))
        held: dict[int, HeldBack] = {}
        ended = set()
        for held_id, member_id, last_id, last_at, reason, failure in rows:
            first = held.setdefault(member_id, HeldBack(held_id, member_id, last_id, last_at, ()))
            held[member_id] = replace(first, receipts=(*first.receipts, *map(int, reason.split(":")[1:])))
            if failure:  # the transport refused the late wake
                ended.add(member_id)
        return {member_id: entry for member_id, entry in held.items()
                if member_id not in ended and await db.scalar(select(entry.unread))}

    async def _may_wake_held_back(self, db: AsyncSession, entry: HeldBack, now: datetime,
                                  *, claimed_at: datetime | None = None) -> bool:
        """Every condition of a late wake, read again. Anything unclear answers no and changes nothing."""
        if now - entry.last_at < timedelta(seconds=AUTO_NUDGE_COOLDOWN_SECONDS):
            return False
        member = await db.get(MailTeamMember, entry.member_id, populate_existing=True)
        if member is None:
            return False
        try:
            status = (await agent_status_service.for_members(db, [member])).get(member.id)
        except (OSError, ValueError):
            return False
        if (status is None or status.activity_state != "idle" or status.idle_since is None
                or status.waiting_input is not None):
            return False
        # The native read can take long. All that follows is read after it.
        preset = await db.get(AgentTeamPreset, member.team_preset_id, populate_existing=True) \
            if member.team_preset_id else None
        enabled = preset.wake_followup_enabled if preset is not None else None
        if not (settings.wake_followup_enabled if enabled is None else enabled):
            return False
        if preset is not None and not preset.autonomy_enabled and await db.scalar(select(exists().where(
                TeamGithubScope.preset_id == preset.id, TeamGithubScope.enabled.is_(True)))):
            return False  # the automation of this team is paused; a team without a repository scope has none
        if member.team_slot_id is not None:
            items = await db.scalars(select(GithubWorkItem).where(GithubWorkItem.owner_slot_id == member.team_slot_id))
            for item in items.all():
                if await db.scalar(select(blocking_observation_wait(item, now))):
                    return False
        try:
            target = await agent_mail_service._nudge_session_for_member(db, member.id, now)
            if target.provider == "opencode-cli":
                agent_mail_service._require_opencode_2_pane(target)
        except MailWakeError:
            return False
        recent = datetime.utcnow() - timedelta(seconds=HELD_CLAIM_SECONDS)
        if claimed_at is not None and claimed_at < recent:
            return False  # another sweep can have the claim by now
        attempt = MailWakeAttempt
        wanted = await db.scalar(select(and_(
            entry.unread,
            ~exists().where(attempt.member_id == member.id, attempt.id > entry.last_id, or_(
                attempt.result.in_(TYPED_RESULTS),
                and_(attempt.result == "attempted", attempt.reason_code != entry.reason,
                     attempt.created_at >= recent))),
        )))
        # Nothing awaits between these last two answers and the transport.
        return bool(wanted) and hold_code() is None

    @staticmethod
    async def _claim_held_back(db: AsyncSession, entry: HeldBack) -> MailWakeAttempt | None:
        """One claimant at a time, also in several processes. None for every other one.

        `_wake_member` commits an "attempted" row before it types. A claim without one was abandoned before the
        delivery and expires. With one, the outcome of the send is unknown: it is never sent a second time.
        """
        attempt = MailWakeAttempt
        await db.commit()  # the write below must open the transaction: SQLite then waits for the other writer
        # This write changes nothing. It locks the row on PostgreSQL and the database on SQLite until the commit.
        locked = await db.execute(update(attempt).where(attempt.id == entry.id, attempt.failure_code.is_(None))
                                  .values(result=attempt.result).execution_options(synchronize_session=False))
        taken = await db.scalar(select(exists().where(
            attempt.member_id == entry.member_id, attempt.reason_code == entry.reason,
            or_(attempt.result.in_(("attempted", *TYPED_RESULTS)), and_(
                attempt.result == "claimed",
                attempt.created_at >= datetime.utcnow() - timedelta(seconds=HELD_CLAIM_SECONDS))))))
        if locked.rowcount != 1 or taken:
            await db.rollback()
            return None
        claim = attempt(member_id=entry.member_id, actor_type="server", source="auto_nudge", reason_code=entry.reason,
                        correlation_id=uuid4().hex, result="claimed", created_at=datetime.utcnow())
        db.add(claim)
        await db.commit()
        return claim

    @staticmethod
    async def _first_deferral(db: AsyncSession, entry: HeldBack) -> MailWakeAttempt | None:
        """The first try of the late wake that found other input in the box."""
        return (await db.scalars(select(MailWakeAttempt).where(
            MailWakeAttempt.member_id == entry.member_id, MailWakeAttempt.reason_code == entry.reason,
            MailWakeAttempt.result == "deferred",
        ).order_by(MailWakeAttempt.id).limit(1))).first()

    @staticmethod
    async def _box_refuses_a_wake(db: AsyncSession, member_id: int, now: datetime) -> bool:
        """The member's input box holds other input now, by the rule of the send. This types nothing."""
        try:
            session = await agent_mail_service._nudge_session_for_member(db, member_id, now)
        except MailWakeError:
            return False
        await db.commit()  # no read transaction stays open while the pane is read
        async with agent_mail_service._pane_lock(session.pane_id):  # not during a send: its text is half there
            try:
                await asyncio.to_thread(unsent.look_before_typing, session.provider, session.pane_id,
                                        unsent.pane_key(session.pane_id, session.pid))
            except MailWakeError:
                return True
        return False

    async def _send_held_back(self, db: AsyncSession, entry: HeldBack, now: datetime) -> bool:
        if not await self._may_wake_held_back(db, entry, now):
            return False
        # The audit already says why the wake waits. While the box stays so, there is nothing to add.
        if await self._first_deferral(db, entry) and await self._box_refuses_a_wake(db, entry.member_id, now):
            return False
        claim = await self._claim_held_back(db, entry)
        if claim is None:
            return False
        claimed_at = claim.created_at
        try:
            await agent_mail_service._wake_member(
                db, entry.member_id, now, reason_code=entry.reason,
                delivery_guard=lambda: self._may_wake_held_back(db, entry, now, claimed_at=claimed_at))
        except MailWakeError as error:
            if error.code.startswith("wake_transport"):
                # As for every wake: a refusal of the transport is recorded and not repeated.
                await db.execute(update(MailWakeAttempt).where(MailWakeAttempt.id == entry.id)
                                 .values(failure_code=error.code))
            else:
                claim.result = "cancelled"  # it must not be woken now: a later sweep looks again
            await db.commit()
            return False
        agent_mail_service._last_auto_nudge_at[entry.member_id] = datetime.utcnow()  # a new cooldown starts
        return True

    async def _rewake(self, db: AsyncSession, now: datetime, *, skip: set[int]) -> list[int]:
        attempts = (await db.scalars(select(MailWakeAttempt).where(
            MailWakeAttempt.result.in_(WAITING_RESULTS),
            MailWakeAttempt.source.in_(WAKE_SOURCES),
            MailWakeAttempt.member_id.is_not(None),
            MailWakeAttempt.unread_count + MailWakeAttempt.pending_count > 0,
            MailWakeAttempt.created_at >= now - timedelta(seconds=MAX_AGE_SECONDS),
        ).order_by(MailWakeAttempt.created_at, MailWakeAttempt.id))).all()
        # The newest delivered wake of a member decides, then the delay applies to it. An older
        # unanswered wake must not trigger a follow-up while a newer wake is still inside its delay.
        newest = {attempt.member_id: attempt for attempt in attempts if attempt.member_id not in skip}
        members = await self._due_members(db, newest, now)
        latest = {member_id: attempt for member_id, attempt in newest.items() if member_id in members}
        if not latest:
            return []
        done = set((await db.scalars(select(MailWakeAttempt.reason_code).where(
            MailWakeAttempt.source == REWAKE_SOURCE,
            MailWakeAttempt.member_id.in_(latest)))).all())
        pending = {member_id: attempt for member_id, attempt in latest.items()
                   if f"rewake:{attempt.id}" not in done}
        silent = [member_id for member_id, attempt in pending.items()
                  if not await self._mail_activity_since(db, member_id, attempt.created_at)]
        if not silent:
            return []
        try:
            statuses = await agent_status_service.for_members(db, [members[member_id] for member_id in silent])
        except (OSError, ValueError):
            logger.warning("Wake follow-up could not read native activity; no member was woken")
            return []
        woken: list[int] = []
        for member_id in silent:
            attempt = pending[member_id]
            if not self._known_idle_before(statuses.get(member_id), attempt.created_at):
                continue
            # Claim the attempt before the transport, in one statement that SQLite runs under its
            # write lock. Another sweep, repository job, process or restart sees the claim, and only
            # one claimant gets a row. The sweep lock alone covers one process, not several.
            if not await self._claim(db, member_id, attempt):
                continue
            try:
                await agent_mail_service._wake_member(
                    db, member_id, now, source=REWAKE_SOURCE, reason_code=f"rewake:{attempt.id}",
                    delivery_guard=self._still_silent(db, members[member_id], attempt, now))
            except MailWakeError as error:
                # The wake records its own refusal. The claim stays, so the refusal is not repeated.
                if error.code == "wake_session_mismatch":
                    await db.execute(update(MailWakeAttempt).where(
                        MailWakeAttempt.source == REWAKE_SOURCE,
                        MailWakeAttempt.reason_code == f"rewake:{attempt.id}",
                        MailWakeAttempt.result == "claimed").values(result="cancelled"))
                    await db.commit()
                logger.debug("Wake follow-up for member %s refused: %s", member_id, error.code)
                continue
            woken.append(member_id)
        return woken

    async def _notify_silent_rewakes(self, db: AsyncSession, now: datetime) -> None:
        """Tell the Leader and the Supervisor, once each, about a member that a wake did not move.

        That is a re-wake that also got no activity, or a late wake that the input box still blocks. The
        evidence rule is the one for the re-wake: no Mail activity since that attempt and a known native idle
        state from before it. Unknown stays unknown and sends nothing. A notice wakes nobody, so it cannot
        start another follow-up and chain.
        """
        rows = (await db.scalars(select(MailWakeAttempt).where(
            MailWakeAttempt.source == REWAKE_SOURCE,
            MailWakeAttempt.result.in_(WAITING_RESULTS),
            MailWakeAttempt.member_id.is_not(None),
            MailWakeAttempt.created_at >= now - timedelta(seconds=MAX_AGE_SECONDS),
        ).order_by(MailWakeAttempt.created_at, MailWakeAttempt.id))).all()
        newest = {row.member_id: row for row in rows}
        candidates = []  # (member, the attempt since which it is silent, the id in the keys, the box blocks it)
        for member_id, member in (await self._due_members(db, newest, now)).items():
            _, _, original = (newest[member_id].reason_code or "").partition(":")
            if original.isdigit():
                candidates.append((member, newest[member_id], int(original), False))
        blocked = {}  # without an age limit, as for the held-back wake itself
        for entry in (await self._held_back(db)).values():
            first = await self._first_deferral(db, entry)
            if first is not None:
                blocked[entry.member_id] = first
        for member_id, member in (await self._due_members(db, blocked, now)).items():
            candidates.append((member, blocked[member_id], blocked[member_id].id, True))
        if not candidates:
            return
        keys = {NOTICE_KEY.format(attempt_id=original, who=who)
                for _, _, original, _ in candidates for who in ("leader", "supervisor")}
        sent = set((await db.scalars(select(MailMessage.delivery_key).where(
            MailMessage.delivery_key.in_(keys)))).all())
        silent = [(member, row, original, box) for member, row, original, box in candidates
                  if not {NOTICE_KEY.format(attempt_id=original, who="leader"),
                          NOTICE_KEY.format(attempt_id=original, who="supervisor")} <= sent
                  and not await self._mail_activity_since(db, member.id, row.created_at)]
        if not silent:
            return
        try:
            statuses = await agent_status_service.for_members(db, [member for member, _, _, _ in silent])
        except (OSError, ValueError):
            logger.warning("Wake follow-up could not read native activity; no notice was sent")
            return
        for member, row, original, box in silent:
            if not self._known_idle_before(statuses.get(member.id), row.created_at):
                continue
            # A free box gets the late wake instead. A screen that is not recognised proves nothing.
            if box and not await self._box_refuses_a_wake(db, member.id, now):
                continue
            # Refresh policy and Mail after observing the member.
            current = await self._due_members(db, {member.id: row}, now)
            if member.id not in current or await self._mail_activity_since(db, member.id, row.created_at):
                continue
            await self._send_notices(db, current[member.id], row, original, sent, blocked=box)

    async def _send_notices(self, db: AsyncSession, member: MailTeamMember, attempt: MailWakeAttempt,
                            original: int, sent: set[str], *, blocked: bool = False) -> None:
        preset = await db.get(AgentTeamPreset, member.team_preset_id) if member.team_preset_id else None
        if preset is None:
            return  # not on a team: there is nobody to tell
        item = None
        if member.team_slot_id is not None:
            item = (await db.scalars(select(GithubWorkItem).where(
                GithubWorkItem.owner_slot_id == member.team_slot_id,
                GithubWorkItem.dispatch_status.in_(ACTIVE_ITEM_STATUSES),
            ).order_by(GithubWorkItem.id.desc()).limit(1))).first()
        work = (f"issue #{item.issue_number} ({item.issue_title})" if item is not None
                else "no active work item")
        at = f"{attempt.created_at:%Y-%m-%d %H:%M:%S} UTC"
        if blocked:
            subject = f"A wake cannot be sent: {member.display_name}"
            what = (f"A wake for {member.display_name} waits. The input box is not free: it holds unsent input "
                    "or shows an open question.")
            seen = [f"- Blocked since {at}",
                    "- Seen: no Mail read, ack or sent message since then, and the native state was idle from "
                    "before it.",
                    "- The server types nothing onto that input. It sends the wake when the box is free."]
        else:
            subject = f"No activity after a re-wake: {member.display_name}"
            what = f"{member.display_name} did not act after a wake and a re-wake."
            seen = [f"- Re-woken at {at}",
                    "- Seen: no Mail read, ack or sent message since the re-wake, and the native state was idle "
                    "from before it."]
        body = "\n".join([
            what, "", f"- Work: {work}", *seen, "",
            "This is a best-effort observation, not proof. This notice grants no authority and wakes nobody."])
        payload = {"notice": "wake_followup_silent", "member_id": member.id, "slot_id": member.team_slot_id,
                   "attempt_id": original, "issue_number": item.issue_number if item is not None else None}
        leader_key = NOTICE_KEY.format(attempt_id=original, who="leader")
        supervisor_key = NOTICE_KEY.format(attempt_id=original, who="supervisor")
        leader = None
        if preset.leader_slot_id is not None and leader_key not in sent:
            leader = (await db.scalars(select(MailTeamMember).where(
                MailTeamMember.team_preset_id == preset.id,
                MailTeamMember.team_slot_id == preset.leader_slot_id,
            ).order_by(MailTeamMember.updated_at.desc(), MailTeamMember.id.desc()).limit(1))).first()
        if leader is not None:
            await agent_mail_service.send_message(db, MailMessageCreate(
                recipient_member_id=leader.id, audience_type="member", audience_id=str(leader.id),
                subject=subject, body_markdown=body, payload=payload),
                sender_type="system", commit=False, auto_nudge=False, delivery_key=leader_key)
        if preset.supervisor_actor_id is None and supervisor_key not in sent:
            await record_uncovered_notice(db, preset.id, "wake_followup_silent")
        elif supervisor_key not in sent:
            try:
                async with db.begin_nested():
                    # The Supervisor reads only strictly shaped system notices (see
                    # agent_team_supervisor_service.is_supervisor_message): a fixed subject and an
                    # exact payload. The member and the work item are in the body.
                    db.add(MailMessage(
                        kind="message", audience_type="team_preset", audience_id=str(preset.id),
                        subject=SUPERVISOR_NOTICE_SUBJECT, body_markdown=body, delivery_key=supervisor_key,
                        payload={**payload, "supervisor_actor_id": preset.supervisor_actor_id}))
                    await db.flush()
            except IntegrityError:
                pass  # another sweep or process wrote it first: exactly one is kept
        await db.commit()

    @staticmethod
    async def _claim(db: AsyncSession, member_id: int, attempt: MailWakeAttempt) -> bool:
        """Insert the claim row unless a rewake row for this attempt exists. True for the one claimant."""
        reason = f"rewake:{attempt.id}"
        taken = exists().where(MailWakeAttempt.source == REWAKE_SOURCE, MailWakeAttempt.reason_code == reason)
        claim = select(
            literal(member_id), literal("server"), literal(REWAKE_SOURCE), literal(reason),
            literal(uuid4().hex), literal(attempt.unread_count), literal(attempt.pending_count),
            literal("claimed"), literal(datetime.utcnow()),
        ).where(~taken)
        result = await db.execute(insert(MailWakeAttempt).from_select(
            ["member_id", "actor_type", "source", "reason_code", "correlation_id", "unread_count",
             "pending_count", "result", "created_at"], claim))
        await db.commit()
        return result.rowcount == 1

    def _still_silent(self, db: AsyncSession, member: MailTeamMember, attempt: MailWakeAttempt, now: datetime):
        """Recheck policy and evidence just before transport."""
        since = attempt.created_at

        async def guard() -> bool:
            if await self._mail_activity_since(db, member.id, since):
                return False
            try:
                fresh = await agent_status_service.for_members(db, [member])
            except (OSError, ValueError):
                return False
            if not self._known_idle_before(fresh.get(member.id), since):
                return False
            if not await self._due_members(db, {member.id: attempt}, now):
                return False
            # The native read awaited. The member can have read or acked Mail meanwhile, so the last
            # word before the transport is the Mail check. Nothing awaits between this and the send.
            return not await self._mail_activity_since(db, member.id, since)
        return guard

    @staticmethod
    async def _mail_activity_since(db: AsyncSession, member_id: int, since: datetime) -> bool:
        """The member read or acked mail, or sent a message, at or after the wake.

        One statement observes receipts and sent messages together. Two statements would leave a gap
        in which a read committed after the first one is missed.
        """
        activity = select(or_(
            exists().where(MailReceipt.member_id == member_id,
                           or_(MailReceipt.read_at >= since, MailReceipt.acked_at >= since)),
            exists().where(MailMessage.sender_member_id == member_id, MailMessage.created_at >= since),
        ))
        return bool(await db.scalar(activity))

    @staticmethod
    def _known_idle_before(status, since: datetime) -> bool:
        """True only for a known idle state whose last native event is older than the wake."""
        if status is None or status.activity_state != "idle" or status.idle_since is None:
            return False
        return _naive_utc(status.idle_since) < since


wake_followup_service = WakeFollowupService()
