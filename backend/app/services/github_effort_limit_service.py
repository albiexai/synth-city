"""Effort limit of a dispatched work item (#938, option C).

An approved plan's estimate becomes the item's effort limit, bounded by the scope's ``max_item_effort_minutes``.
A ledger of elapsed *working* time is advanced by the scope monitor; reaching the limit sends one notice to the
Leader and the owner; the Leader may extend the limit once. The ledger is advisory: it never ends, expires or
escalates work. The idle monitor stays the only fail-safe, and no expiry is added or changed here.
"""
from __future__ import annotations

import logging
import math
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from sqlalchemy import exists, or_, select, update
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.database import (
    AgentTeamSlot, GithubAttemptScopeRevision, GithubWorkItem, GithubWorkspace, MailMessage, TeamGithubScope,
)
from app.models.schemas import (
    DEFAULT_EFFORT_EXTENSION_CAP_MINUTES, DEFAULT_EFFORT_EXTENSION_CAP_PERCENT, DEFAULT_PLAN_ESTIMATE_MINUTES,
)
from app.services import agent_activity_service as activity
from app.services import decision_wait_service as decision_waits
from app.services.github_terminal_revision_service import TERMINAL_ITEMS
from app.services.sqlite_busy_retry import sqlite_error_name

logger = logging.getLogger(__name__)

# A single tick adds at most this much, so a missed monitor never books a long gap as work.
MAX_TICK_SECONDS = 300
_REASON_LIMIT = 500
# #2623: idle states whose observation time is no earlier than the end of the owner's turn.
_DATED_IDLE_REASONS = ("native_turn_completed", "native_turn_interrupted", "native_input_requested")
# An extension serves the working attempt and its review corrections: a PR under review is "verifying" (#1059).
_EXTENDABLE_STATUSES = ("dispatched", "verifying")
_UNSET = object()


def _acknowledged():
    """Whether the owner acknowledged what the item works on now: its plan or amendment, or its continuation (#3005).

    An item does not record every acknowledged continuation as its own acknowledgement, because the merge reads that
    one as an approval. A later amendment request stops the work, but the continuation before it stays active.
    """
    current, amendment = GithubAttemptScopeRevision, aliased(GithubAttemptScopeRevision)
    return or_(GithubWorkItem.ack_received_at.is_not(None), exists(select(current.id).where(
        current.work_item_id == GithubWorkItem.id, current.dispatch_nonce == GithubWorkItem.dispatch_nonce,
        current.revision == GithubWorkItem.active_scope_revision, current.phase == GithubWorkItem.attempt_phase,
        current.owner_slot_id == GithubWorkItem.owner_slot_id, current.status == "active",
        current.approved_at.is_not(None), current.acknowledged_at.is_not(None),
        ~exists(select(amendment.id).where(
            amendment.work_item_id == current.work_item_id, amendment.dispatch_nonce == current.dispatch_nonce,
            amendment.origin_kind == "scope_amendment", amendment.revision > current.revision)),
    ).correlate(GithubWorkItem)))


class EffortLimitError(ValueError):
    def __init__(self, code: str, *, status_code: int = 409, message: str | None = None):
        self.code = code
        self.status_code = status_code
        super().__init__(message or code)


@asynccontextmanager
async def _keep_loaded(db: AsyncSession):
    """Commit without expiring the caller's loaded rows: the monitor holds scope and slot objects across a tick."""
    session = db.sync_session
    previous, session.expire_on_commit = session.expire_on_commit, False
    try:
        yield
    finally:
        session.expire_on_commit = previous


async def _finish_advisory_failure(db: AsyncSession, error: BaseException) -> None:
    # A failed outer flush or invalidated connection cannot be treated as an advisory miss.
    if not db.is_active or (isinstance(error, DBAPIError) and error.connection_invalidated):
        raise error
    if sqlite_error_name(error) == "SQLITE_BUSY_SNAPSHOT":
        # ROLLBACK TO leaves the outer WAL snapshot in place. End that read transaction,
        # keeping the ORM rows loaded for the monitor. Other errors retain the outer work.
        async with _keep_loaded(db):
            await db.commit()


def _minutes_text(value) -> str:
    from app.services.request_preflight import _minutes_text as text

    return text(value)


def _used_minutes(item) -> int:
    """The ledger's used minutes, counting a started one, so what is left is never overstated (#2623)."""
    return math.ceil((getattr(item, "effort_elapsed_seconds", None) or 0) / 60)


def _overrun_minutes(item, limit_minutes: int, extension_minutes: int) -> int:
    """The used minutes past the limit and its extensions (#2623)."""
    return max(0, _used_minutes(item) - limit_minutes - extension_minutes)


def approximate_minutes(item) -> tuple[int, int] | None:
    """The ledger's minutes used and what is left of the limit and its extensions (#2623); approximate."""
    limit = getattr(item, "effort_limit_minutes", None)
    if limit is None:
        return None
    used = _used_minutes(item)
    return used, max(0, limit + (item.effort_extension_minutes or 0) - used)


def plan_split_suggestion(limit_minutes: int) -> str:
    return f"Split the issue into parts estimated at {limit_minutes} active minutes or less."


class GithubEffortLimitService:
    @staticmethod
    def plan_estimate_limit(scope) -> int:
        configured = getattr(scope, "max_plan_estimate_minutes", None)
        default_or_override = DEFAULT_PLAN_ESTIMATE_MINUTES if configured is None else configured
        return min(default_or_override, scope.max_item_effort_minutes)

    def initial_plan_limit(self, plan_metadata, scope) -> int | None:
        """Validate a new plan against both the item ceiling and its plan limit."""
        effort_limit = self.limit_for_plan(plan_metadata, scope)
        if effort_limit is None:
            return None
        plan_limit = self.plan_estimate_limit(scope)
        if effort_limit > plan_limit:
            raise EffortLimitError(
                "plan_estimate_exceeds_limit", status_code=400,
                message=(f"The estimate exceeds this scope's {plan_limit}-minute plan limit "
                         f"(max_plan_estimate_minutes). {plan_split_suggestion(plan_limit)}"),
            )
        return effort_limit

    def limit_for_plan(self, plan_metadata, scope) -> int | None:
        """The effort limit a plan's estimate asks for, or ``None`` when it states no estimate.

        An estimate above the scope ceiling is refused; one that cannot be read is refused rather than guessed.
        """
        if not isinstance(plan_metadata, dict) or plan_metadata.get("estimate_active_minutes") is None:
            return None
        from app.services.request_preflight import estimate_upper_bound

        upper = estimate_upper_bound(plan_metadata["estimate_active_minutes"])
        if upper is None:
            raise EffortLimitError("effort_estimate_invalid", status_code=400,
                                   message="The estimate must be a positive number of minutes or a low and high pair.")
        ceiling = scope.max_item_effort_minutes
        if upper > ceiling:
            raise EffortLimitError(
                "effort_estimate_exceeds_ceiling", status_code=400,
                message=(f"The estimate's upper bound is {_minutes_text(upper)} minutes; this scope allows at most "
                         f"{ceiling} minutes of effort per item (max_item_effort_minutes). Narrow or split the "
                         "issue, or ask an operator to raise the scope setting."))
        return math.ceil(upper)

    @staticmethod
    def extension_cap(limit_minutes: int, scope=None) -> int:
        """Bound one Leader extension by minutes and a percentage of the original limit."""
        minutes = getattr(scope, "effort_extension_cap_minutes", DEFAULT_EFFORT_EXTENSION_CAP_MINUTES)
        percent = getattr(scope, "effort_extension_cap_percent", DEFAULT_EFFORT_EXTENSION_CAP_PERCENT)
        return max(0, min(minutes, limit_minutes * percent // 100))

    @staticmethod
    def ceiling_room(limit_minutes: int, extension_minutes: int, ceiling_minutes) -> int | None:
        """The minutes the limit and its extensions leave under ``max_item_effort_minutes``, or ``None`` unread."""
        if isinstance(ceiling_minutes, int) and not isinstance(ceiling_minutes, bool):
            return max(0, ceiling_minutes - limit_minutes - extension_minutes)
        return None

    @classmethod
    def extension_cap_for(
        cls, limit_minutes: int, ceiling_minutes, extension_minutes: int = 0, *, scope=None,
    ) -> int:
        """The most the next extension may add (#968, #1101): the per-step cap, clamped to the room under the ceiling.

        The per-step cap comes from the original limit, so repeated steps never grow it. A ceiling that cannot be
        read leaves the per-step cap.
        """
        cap = cls.extension_cap(limit_minutes, scope)
        room = cls.ceiling_room(limit_minutes, extension_minutes, ceiling_minutes)
        return cap if room is None else min(cap, room)

    @classmethod
    def effort_view(cls, item, scope) -> dict | None:
        """What an item's recorded estimate, limit and extension look like in a view, or ``None`` without a limit.

        Plain numbers only: no nonce, no lease. The used and left minutes come from the ledger and are approximate.
        ``extension_cap_minutes`` is the most the Leader may ask for next: the per-step cap within the room left under
        the ceiling (#1101) after any overrun, which an extension adds as well (#2623).
        """
        limit = getattr(item, "effort_limit_minutes", None)
        if limit is None:
            return None
        extension = item.effort_extension_minutes or 0
        ceiling = getattr(scope, "max_item_effort_minutes", None)
        used, left = approximate_minutes(item)
        return {
            "estimate_minutes": item.effort_estimate_minutes,
            "limit_minutes": limit,
            "extension_minutes": extension,
            "effective_limit_minutes": limit + extension,
            "ceiling_minutes": ceiling,
            "extension_cap_minutes": cls.extension_cap_for(
                limit, ceiling, extension + _overrun_minutes(item, limit, extension), scope=scope),
            "approximate_used_minutes": used, "approximate_left_minutes": left,
        }

    # -- ledger -----------------------------------------------------------------------------------------------------

    async def tick_scope(self, db: AsyncSession, scope, *, now: datetime | None = None) -> None:
        """Advance the scope's limited items while they can count time or have terminal cleanup left."""
        items = (await db.execute(
            select(GithubWorkItem.id, GithubWorkItem.dispatch_status, AgentTeamSlot.provider)
            .outerjoin(AgentTeamSlot, AgentTeamSlot.id == GithubWorkItem.owner_slot_id)
            .where(GithubWorkItem.scope_id == scope.id, GithubWorkItem.effort_limit_minutes.is_not(None),
                   or_(GithubWorkItem.dispatch_status.not_in(TERMINAL_ITEMS),
                       GithubWorkItem.effort_last_tick_at.is_not(None), decision_waits.pending_effort_waits()))
        )).all()
        observations = None
        observe = any(row.provider == "codex-cli" and row.dispatch_status not in TERMINAL_ITEMS for row in items)
        for row in items:
            if observe:
                break
            try:  # #2623: an owner of any harness is observed when a decision wait reaches the gap to be counted.
                item = await db.get(GithubWorkItem, row.id, populate_existing=True)
                observe = (item.dispatch_status == "dispatched" and item.effort_last_tick_at is not None
                           and bool(await decision_waits.item_wait_intervals(db, item, since=item.effort_last_tick_at)))
            except Exception as exc:
                logger.warning("effort_wait_read_failed work_item_id=%s error_type=%s", row.id, type(exc).__name__)
        if observe:
            try:
                async with db.begin_nested():
                    observations = await activity.observe_poll_team(db, scope.preset_id, timeout=2, source="effort_ledger")
            except Exception as exc:
                await _finish_advisory_failure(db, exc)
                observations = None
                logger.warning("effort_provider_observation_failed scope_id=%s error_type=%s",
                               scope.id, type(exc).__name__)
        for row in items:
            try:
                await self.tick_item(db, row.id, now=now, provider_observations=observations)
            except Exception as exc:
                await _finish_advisory_failure(db, exc)
                logger.warning("effort_ledger_tick_failed work_item_id=%s error_type=%s", row.id, type(exc).__name__)

    async def _owner_lease(self, db, item):
        """The attempt's leased workspace and owner harness, or ``None`` when the item holds no usable lease."""
        if item.dispatch_status in TERMINAL_ITEMS:
            return None
        return (await db.execute(
            select(GithubWorkspace.leased_at, GithubWorkspace.leased_owner_pid, GithubWorkspace.leased_owner_proc_start,
                   AgentTeamSlot.provider)
            .join(TeamGithubScope, TeamGithubScope.id == GithubWorkspace.scope_id)
            .join(AgentTeamSlot, AgentTeamSlot.preset_id == TeamGithubScope.preset_id)
            .where(GithubWorkspace.leased_item_id == item.id, GithubWorkspace.scope_id == item.scope_id,
                   GithubWorkspace.enabled.is_(True), GithubWorkspace.lease_token.is_not(None),
                   GithubWorkspace.leased_owner_pid.is_not(None),
                   GithubWorkspace.leased_owner_proc_start.is_not(None),
                   AgentTeamSlot.id == item.owner_slot_id, AgentTeamSlot.enabled.is_(True))
        )).one_or_none()

    @staticmethod
    def _observed_on_lease(item, lease, observed, now) -> datetime | None:
        """The observation's time when it is of the leased pane during this attempt, else ``None``."""
        if not (lease and lease.leased_at and observed and observed.binding_identity
                and observed.observed_at and observed.observed_at.tzinfo):
            return None
        when = observed.observed_at.astimezone(UTC).replace(tzinfo=None)
        if (observed.pane_lifetime != (lease.leased_owner_pid, lease.leased_owner_proc_start)
                or not lease.leased_at <= when <= now
                or (item.dispatched_at is not None and item.dispatched_at > when)):
            return None
        return when

    async def _waited_idle_seconds(self, db, item, observed, *, last: datetime, now: datetime) -> int:
        """#2623: the seconds since ``last`` in a recorded decision wait with the owner proven not working.

        The proof is the current observation of the leased pane. A turn that ended dates the idle time from that
        end. A shown input prompt dates it from the start of its recorded episode; a cleared prompt proves nothing,
        because its end is only the time it was seen gone. Anything else counts as work.
        """
        lease = await self._owner_lease(db, item)
        when = self._observed_on_lease(item, lease, observed, now)
        if when is None or observed.state != "idle":
            return 0
        waited = await decision_waits.item_wait_intervals(db, item, since=last)
        if observed.reason in _DATED_IDLE_REASONS:
            idle_from = when
        elif observed.reason == "native_input_wait":
            prompts = await decision_waits.open_input_wait_starts(db, item.owner_slot_id, since=lease.leased_at)
            if not prompts:
                return 0
            idle_from = max(prompts)
        else:
            return 0
        covered, total = max(last, idle_from), 0.0
        for start, end in sorted(waited, key=lambda span: span[0]):
            stop = min(end or now, now)
            if stop > max(start, covered):
                total += (stop - max(start, covered)).total_seconds()
                covered = stop
        return int(total)

    async def _provider_blocked(self, db, item, observed, now):
        lease = await self._owner_lease(db, item)
        if lease is not None and lease.provider != "codex-cli":
            lease = None
        blocked_at = recovered_at = None
        when = self._observed_on_lease(item, lease, observed, now)
        if when is not None:
            if (observed.reason == activity.PROVIDER_USAGE_LIMIT
                    and item.dispatch_status == "dispatched" and item.ack_received_at is not None):
                blocked_at = when
            elif observed.state in ("working", "idle"):
                recovered_at = when
        return await decision_waits.reconcile_provider_wait(
            db, item, lease_at=lease.leased_at if lease else None,
            blocked_at=blocked_at, recovered_at=recovered_at, now=now)

    async def tick_item(self, db: AsyncSession, item_id: int, *, now: datetime | None = None,
                        seen_last_tick=_UNSET, provider_observations=None) -> str:
        """Advance one item's ledger; the result is skipped, reset, started, counted or lost.

        The update is a compare-and-swap on the last tick the caller read, so two ticks can never both count the
        same span. Time is booked only between two ticks that both found the item working.
        """
        now = now or datetime.utcnow()
        item = (await db.execute(select(GithubWorkItem).where(GithubWorkItem.id == item_id)
                                 .execution_options(populate_existing=True))).scalar_one_or_none()
        if item is None:
            return "skipped"
        terminal = item.dispatch_status in TERMINAL_ITEMS
        if terminal and item.effort_last_tick_at is None and not await db.scalar(
            select(decision_waits.pending_effort_waits()).select_from(GithubWorkItem).where(GithubWorkItem.id == item_id)
        ):
            if item.effort_limit_minutes is None:
                return "skipped"
            return "reset" if seen_last_tick is _UNSET or seen_last_tick is None else "lost"
        async with _keep_loaded(db):
            ended = await self._end_ceiling_waits(db, item, now=now)
            if terminal:
                await self._record_effort_waits(db, item.id, now=now)
            if ended or terminal:
                await db.commit()
        if item.effort_limit_minutes is None:
            return "skipped"
        from app.services.owner_observation_pause import blocking_observation_wait

        last = item.effort_last_tick_at if seen_last_tick is _UNSET else seen_last_tick
        try:
            async with _keep_loaded(db):
                async with db.begin_nested():
                    # Serialize the evidence and ledger so concurrent polls can't open duplicate
                    # provider intervals or count through a recorded stall.
                    locked = await db.execute(update(GithubWorkItem).where(
                        GithubWorkItem.id == item.id, GithubWorkItem.dispatch_nonce == item.dispatch_nonce,
                        GithubWorkItem.dispatch_status == item.dispatch_status,
                        GithubWorkItem.ack_received_at == item.ack_received_at,
                        GithubWorkItem.owner_slot_id == item.owner_slot_id,
                        GithubWorkItem.active_scope_revision == item.active_scope_revision,
                        GithubWorkItem.last_nudge_at == item.last_nudge_at,
                        GithubWorkItem.continuation_nudged_at == item.continuation_nudged_at,
                        GithubWorkItem.effort_limit_minutes == item.effort_limit_minutes,
                        GithubWorkItem.effort_last_tick_at == last,
                    ).values(effort_last_tick_at=GithubWorkItem.effort_last_tick_at)
                        .execution_options(synchronize_session=False))
                    result = "lost"
                    if locked.rowcount == 1:
                        observed = (provider_observations or {}).get(item.owner_slot_id)
                        provider_blocked = await self._provider_blocked(db, item, observed, now)
                        working = (item.dispatch_status == "dispatched" and item.ack_received_at is not None
                                   and not provider_blocked and not await db.scalar(select(
                                       blocking_observation_wait(item, now))))
                        gap = 0
                        if not working:
                            result = "reset"
                        elif last is None or item.ack_received_at > last:
                            # A restart or another acknowledgement opens a fresh working span.
                            result = "started"
                        else:
                            result = "counted"
                            waited = await self._waited_idle_seconds(db, item, observed, last=last, now=now)
                            gap = max(0, min(int((now - last).total_seconds()) - waited, MAX_TICK_SECONDS))
                        if not terminal or last is not None:
                            await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item.id).values(
                                effort_elapsed_seconds=GithubWorkItem.effort_elapsed_seconds + gap,
                                effort_last_tick_at=now if working else None,
                            ).execution_options(synchronize_session=False))
                await db.commit()
        except OperationalError as error:
            await _finish_advisory_failure(db, error)
            return "lost"  # another writer won the race: this tick counts nothing
        if result == "counted":
            async with _keep_loaded(db):
                await db.refresh(item)
                await self._notify_at_limit(db, item, now=now)
        return result

    async def _notify_at_limit(self, db: AsyncSession, item: GithubWorkItem, *, now: datetime) -> None:
        limit = item.effort_limit_minutes + item.effort_extension_minutes
        if item.effort_elapsed_seconds < limit * 60:
            return
        from app.services.agent_mail_service import agent_mail_service

        owner, leader = await agent_mail_service._dispatch_participants(db, item)
        # The body is fixed for one delivery key (the Mail layer rejects a changed body), so it carries the limit,
        # never the moving elapsed time. A key per extension state sends the notice once, and once more after an
        # extension; a rerun after a crash sends each notice exactly once.
        body = (f"Issue #{item.issue_number}: the advisory elapsed working time from the system ledger reached the "
                f"effort limit of {limit} minutes (limit {item.effort_limit_minutes}, extension "
                f"{item.effort_extension_minutes}). This is not the owner's reported active effort. Nothing was "
                "stopped or expired. The ledger is an approximation: a round trip between two ticks that leaves no "
                "trace on the row can add at most one tick gap, capped at 300 seconds. The Leader may extend the "
                "limit with synth_city_extend_effort_limit, and extend again up to the scope ceiling, or stop the "
                "work; the owner reports the active effort and says if the work needs more.")
        for role, member in (("leader", leader), ("owner", owner)):
            if member is None:
                continue
            await agent_mail_service.send_direct_message(
                db, recipient_member_id=member.id, subject=f"Effort limit reached: issue #{item.issue_number}",
                body_markdown=body,
                payload={"kind": "github_effort_limit_reached", "work_item_id": item.id,
                         "limit_minutes": item.effort_limit_minutes, "extension_minutes": item.effort_extension_minutes},
                delivery_key=f"github-effort:{item.id}:{item.dispatch_nonce}:{item.effort_extension_minutes}:{role}")
        await self._record_effort_waits(db, item.id, now=now)
        await db.commit()

    async def _record_effort_waits(self, db: AsyncSession, item_id: int, *, now: datetime,
                                   extended_by: int | None = None, extended_from: int | None = None) -> None:
        """#1299: rebuild the attempt's effort waits from durable evidence (V1 review 6067843784).

        The Mail layer commits a notice on its own, so an interruption or a concurrent extension can fall between a
        Leader notice and its wait start. Each Leader notice therefore starts one wait whenever this runs: after the
        notices, inside each extension and when the item ends. A higher extension total ends it: answered by the
        Leader at the extension that raised the notice's own total, otherwise unattributed when found, which can be
        later than the real end. The item's end ends every open one.
        """
        row = (await db.execute(select(
            GithubWorkItem.dispatch_nonce, GithubWorkItem.dispatch_status, GithubWorkItem.effort_extension_minutes,
            GithubWorkItem.effort_extension_decided_at, GithubWorkItem.created_at,
        ).where(GithubWorkItem.id == item_id))).one_or_none()
        if row is None:
            return
        nonce, status, total, extended_at, created_at = row
        # Every attempt's notices in this item lifetime (V1 review 6068009562): a reused item id's are older.
        prefix = f"github-effort:{item_id}:"
        sent = (await db.scalars(select(MailMessage).where(
            MailMessage.delivery_key.startswith(prefix, autoescape=True),
            MailMessage.created_at >= created_at).order_by(MailMessage.id))).all()
        owners = {m.delivery_key.rsplit(":", 1)[0]: m.recipient_member_id
                  for m in sent if m.delivery_key.endswith(":owner")}
        notices = [m for m in sent if m.delivery_key.endswith(":leader")]
        source = "github_effort_limit_service._record_effort_waits"
        for notice in notices:  # the owner notified with it, never the current assignment; else unknown
            await decision_waits.record_effort_wait_started(
                db, item_id=item_id, notice_id=notice.id, noticed_at=notice.created_at,
                owner_member_id=owners.get(notice.delivery_key.rsplit(":", 1)[0]),
                leader_member_id=notice.recipient_member_id, source=source)
        for notice in notices:
            noticed_total = (notice.payload or {}).get("extension_minutes", total)
            # Only this attempt's extensions end its notices; an earlier attempt's close on the item's end.
            if notice.delivery_key.startswith(f"{prefix}{nonce}:") and noticed_total < total:
                answered = noticed_total == extended_from
                await decision_waits.record_effort_wait_ended(
                    db, item_id=item_id, notice_ids=[notice.id], outcome="extended",
                    ended_at=(extended_at or now) if answered or extended_from is None else now,
                    answered_by_member_id=extended_by if answered else None, source=source)
        if status in TERMINAL_ITEMS:
            await decision_waits.record_effort_wait_ended(
                db, item_id=item_id, outcome="item_ended", ended_at=now, source=source)

    async def _end_ceiling_waits(self, db: AsyncSession, item: GithubWorkItem, *, now: datetime) -> bool:
        """#1300: close a Supervisor ceiling wait the item's end or a new attempt resolved, unattributed.

        The notice belongs to one attempt (its delivery key names the nonce); a new attempt asks anew. Whether
        anything was written.
        """
        from app.services import factory_audit_service as audit

        status, nonce, wrote = item.dispatch_status, item.dispatch_nonce, False
        for start in await decision_waits.open_ceiling_waits(db, item.id):
            notice_id = (start.after_values or {}).get("wait_message_id")
            snapshot, detail = None, None
            if status in TERMINAL_ITEMS:
                outcome, evidence = "item_terminal", {"dispatch_status": status}
            else:
                key = await db.scalar(select(MailMessage.delivery_key).where(MailMessage.id == notice_id))
                noticed = self._notice_attempt(key, item.id)
                # A missing or reused Mail row is no evidence: the wait stays open.
                if noticed is None or noticed == nonce:
                    continue
                # The replacement by its non-secret launch identity: the ledger keeps no nonce or digest of one. A
                # retry clears the nonce but keeps the old launch until the new one is published (V1 review
                # 6070048705), so a launch the notice already named is no evidence of the replacement.
                outcome, evidence = "attempt_ended", {}
                replacement = audit.launch_attempt_key(item.id, item.launch_id)
                if item.launch_id is not None and replacement != (start.context_snapshot or {}).get("launch_attempt"):
                    snapshot = {"launch_attempt": replacement}
                else:
                    detail = "the replacement attempt's launch is not yet known"
            await decision_waits.record_ceiling_wait_ended(
                db, item_id=item.id, notice_ids=[notice_id], outcome=outcome, ended_at=now, evidence=evidence,
                context_snapshot=snapshot, detail=detail, source="github_effort_limit_service.tick_item")
            wrote = True
        return wrote

    @staticmethod
    def _notice_attempt(key: str | None, item_id: int) -> str | None:
        """The attempt nonce a ceiling notice's delivery key names, or ``None`` for a missing or reused Mail row."""
        parts = (key or "").split(":")
        if len(parts) != 4 or parts[:2] != ["github-effort-ceiling", str(item_id)] or parts[3] != "operator":
            return None
        return parts[2]

    async def end_resolved_ceiling_waits(self, db: AsyncSession, *, scope_id: int, ceiling_before, ceiling_after,
                                         actor: dict, correlation_id: str, now: datetime) -> None:
        """#1300: a ceiling change ends a Supervisor ceiling wait only when the change itself makes the asked step fit.

        The room is the one ``extend`` computes, on the item's current limit and extensions: too small before the
        change and enough after it. An item that already ended, or a notice of a replaced attempt, is left for the
        tick, which records that end instead (V1 review 6069720545). Called in the scope change's own transaction.
        """
        from app.models.database import FactoryAuditEvent

        items = (await db.execute(select(
            GithubWorkItem.id, GithubWorkItem.effort_limit_minutes, GithubWorkItem.effort_extension_minutes,
            GithubWorkItem.dispatch_status, GithubWorkItem.dispatch_nonce,
        ).where(GithubWorkItem.scope_id == scope_id, GithubWorkItem.id.in_(select(FactoryAuditEvent.item_id).where(
            FactoryAuditEvent.event_kind == decision_waits.CEILING_STARTED))))).all()
        for item_id, limit, used, status, nonce in items:
            if status in TERMINAL_ITEMS:
                continue
            before = self.ceiling_room(limit or 0, used or 0, ceiling_before)
            after = self.ceiling_room(limit or 0, used or 0, ceiling_after)
            for start in await decision_waits.open_ceiling_waits(db, item_id):
                notice_id = (start.after_values or {}).get("wait_message_id")
                # Only a readable notice of the item's current attempt; a retry reset leaves no current nonce.
                notice = (await db.execute(select(MailMessage.delivery_key, MailMessage.payload)
                                           .where(MailMessage.id == notice_id))).one_or_none()
                if notice is None or nonce is None or self._notice_attempt(notice.delivery_key, item_id) != nonce:
                    continue
                requested = (notice.payload or {}).get("requested_minutes")
                if (not isinstance(requested, int) or before is None or before >= requested
                        or (after is not None and after < requested)):
                    continue
                room = "no ceiling" if after is None else f"{after} minutes of room"
                await decision_waits.record_ceiling_wait_ended(
                    db, item_id=item_id, notice_ids=[notice_id], outcome="ceiling_raised", ended_at=now,
                    actor=actor, source="agent_teams.update_github_scope", correlation_id=correlation_id,
                    before_values={"max_item_effort_minutes": ceiling_before},
                    evidence={"max_item_effort_minutes": ceiling_after},
                    detail=f"the asked {requested} minutes now fit: {room}, {before} before")

    # -- Leader extensions ----------------------------------------------------------------------------------------

    async def _read_activity(self, db: AsyncSession, item: GithubWorkItem, scope, now: datetime):
        """Why an extension must be refused for want of recent owner activity, as ``(code, contact)``.

        ``code`` is ``None`` when the attempt is acknowledged, no current observation wait or pause blocks it, and the
        leased workspace shows owner contact within the owner idle window (the window the idle monitor uses: the
        attempt delivery policy's, then the team's, then the installation's). ``contact`` is the contact time read.
        """
        if not await db.scalar(select(_acknowledged()).select_from(GithubWorkItem).where(GithubWorkItem.id == item.id)):
            return "effort_extension_not_acknowledged", None
        from app.services.owner_observation_pause import blocking_observation_wait

        if await db.scalar(select(blocking_observation_wait(item, now))):
            return "effort_extension_paused", None
        contact = await db.scalar(select(GithubWorkspace.lease_last_owner_contact_at).where(
            GithubWorkspace.leased_item_id == item.id))
        from app.models.database import AgentTeamPreset
        from app.services.factory_delivery_policy import effective_policy, owner_contact_windows

        preset = await db.get(AgentTeamPreset, scope.preset_id, populate_existing=True)
        idle, _ = owner_contact_windows(preset, effective_policy(item, scope))
        window = timedelta(seconds=idle)
        if contact is None or now - contact > window:
            return "effort_extension_no_recent_activity", contact
        return None, contact

    async def extend(self, db: AsyncSession, *, work_item_id: int, dispatch_nonce: str, leader_member_id: int,
                     minutes, reason, expected_extension_minutes=None, evidence=None,
                     now: datetime | None = None) -> dict:
        """Grant one Leader extension step (#1101). A single guarded update decides; a loser changes nothing.

        The Leader may extend repeatedly: each step is within the per-step cap of the original limit, and the limit
        plus every extension stays within the scope ceiling. The step means that many more working minutes from now:
        an overrun is added on top of it, within the same ceiling (#2623).

        The caller states the extension total it saw (#1100). A call whose total is no longer the recorded one is
        refused, so a replayed or concurrent call never grants twice.
        """
        now = now or datetime.utcnow()
        # Take the writer first so two concurrent calls serialize instead of upgrading a read lock.
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == work_item_id)
                         .values(updated_at=GithubWorkItem.updated_at).execution_options(synchronize_session=False))
        item = (await db.execute(select(GithubWorkItem).where(GithubWorkItem.id == work_item_id)
                                 .execution_options(populate_existing=True))).scalar_one_or_none()
        if item is None:
            await db.rollback()
            raise EffortLimitError("work_item_not_found", status_code=404)
        if item.dispatch_nonce != dispatch_nonce:
            await db.rollback()
            raise EffortLimitError("effort_extension_stale")
        from app.services.agent_mail_service import agent_mail_service

        _owner, leader = await agent_mail_service._dispatch_participants(db, item)
        if leader is None or leader.id != leader_member_id:
            await db.rollback()
            raise EffortLimitError("not_item_leader", status_code=403)
        reason = (reason or "").strip()[:_REASON_LIMIT] if isinstance(reason, str) else ""
        if not reason:
            await db.rollback()
            raise EffortLimitError("extension_reason_required", status_code=400)
        evidence = (evidence or "").strip()[:_REASON_LIMIT] if isinstance(evidence, str) else ""
        if not evidence:
            await db.rollback()
            raise EffortLimitError("extension_evidence_required", status_code=400)
        expected = expected_extension_minutes
        if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
            await db.rollback()
            raise EffortLimitError("expected_extension_minutes_required", status_code=400)
        if item.effort_limit_minutes is None:
            await db.rollback()
            raise EffortLimitError("effort_limit_not_set")
        if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 1:
            await db.rollback()
            raise EffortLimitError("extension_exceeds_cap", status_code=400)
        # Keep the values used in refusal messages available after rollback expires the loaded row.
        limit, used, scope_id = item.effort_limit_minutes, item.effort_extension_minutes, item.scope_id
        status = item.dispatch_status
        # Read as it is now: the session may hold an older copy of the scope row (V1 review 5925693104).
        scope = (await db.execute(select(TeamGithubScope).where(TeamGithubScope.id == item.scope_id)
                                  .execution_options(populate_existing=True))).scalar_one_or_none()
        ceiling = getattr(scope, "max_item_effort_minutes", None)
        step_cap = self.extension_cap(limit, scope)
        if used != expected:
            await db.rollback()
            raise self._total_changed(used)
        if minutes > step_cap:
            await db.rollback()
            raise EffortLimitError("extension_exceeds_cap", status_code=400, message=(
                f"One extension is at most {step_cap} minutes for a limit of {limit} minutes."))
        # #2623: the asked minutes are working minutes from now, so time already booked past the limit is added.
        overrun = _overrun_minutes(item, limit, used)
        granted = overrun + minutes
        room = self.ceiling_room(limit, used, ceiling)
        if room is not None and granted > room:
            try:
                # The refusal and the Supervisor's notice use the same writer and validated state.
                if status in _EXTENDABLE_STATUSES and await self._add_ceiling_notice(
                        db, item=item, scope=scope, asked=minutes, requested=granted, room=room,
                        leader_member_id=leader_member_id):
                    await db.commit()
                else:
                    await db.rollback()
            except Exception:
                await db.rollback()
                logger.exception("Could not record the effort ceiling notice for work item %s", work_item_id)
            raise EffortLimitError("extension_exceeds_ceiling", status_code=400, message=(
                f"{room} minutes of room are left: the limit of {limit} minutes plus the extensions of {used} minutes "
                f"may not pass the scope ceiling of {ceiling} minutes (max_item_effort_minutes). The step needs "
                f"{granted} minutes: {minutes} asked and {overrun} already past the limit."))
        refusal, contact = await self._read_activity(db, item, scope, now)
        if refusal is not None:
            await db.rollback()
            raise EffortLimitError(refusal)
        # The writer is held, so nothing can change between the read above and this update; the update still
        # repeats every check (acknowledged, no pause, the same owner contact) so the decision never rests on a
        # read alone.
        from app.services.owner_observation_pause import blocking_observation_wait

        result = await db.execute(update(GithubWorkItem).where(
            GithubWorkItem.id == work_item_id, GithubWorkItem.dispatch_nonce == dispatch_nonce,
            GithubWorkItem.dispatch_status.in_(_EXTENDABLE_STATUSES), GithubWorkItem.effort_limit_minutes.is_not(None),
            GithubWorkItem.effort_extension_minutes == expected, _acknowledged(),
            ~blocking_observation_wait(item, now),
            exists(select(GithubWorkspace.id).where(
                GithubWorkspace.leased_item_id == work_item_id,
                GithubWorkspace.lease_last_owner_contact_at == contact)),
        ).values(effort_extension_minutes=expected + granted, effort_extension_decided_at=now,
                 effort_extension_reason=reason)
            .execution_options(synchronize_session=False))
        if result.rowcount != 1:
            # The writer is held, so another connection cannot have granted in between: a concurrent call waits and
            # is refused above by the expected total. A refused update means this transaction's own row changed.
            await db.rollback()
            raise EffortLimitError("effort_extension_stale")
        from app.services import factory_audit_service as audit

        try:
            # One record per granted extension, in the extension's own transaction (#1100).
            await audit.record_event(
                db, event_kind="effort_extension", source="github_effort_limit_service.extend", occurred_at=now,
                actor=audit.derive_actor(actor_kind="member", member_id=leader_member_id),
                action_outcome="granted", scope_id=scope_id, item_id=work_item_id,
                sanitized_reason=(f"Extended by {minutes} minutes from now (plus {overrun} already past the limit) to "
                                  f"an effective limit of {limit + expected + granted} minutes. "
                                  f"Reason: {reason[:150]} Evidence: {evidence}"))
            await self._record_effort_waits(db, work_item_id, now=now, extended_by=leader_member_id,
                                            extended_from=expected)
        except Exception:
            await db.rollback()
            raise
        await db.commit()
        await db.refresh(item)
        return self._result(item)

    async def _add_ceiling_notice(self, db: AsyncSession, *, item: GithubWorkItem, scope: TeamGithubScope,
                                  asked: int, requested: int, room: int, leader_member_id: int) -> bool:
        """Add (never commit) the Supervisor's notice for a request beyond the ceiling: one per item and attempt.

        The caller holds the writer that validated the refusal. The notice and its wait commit together (#1300).

        Built like the auto-merge notice (#939): a system row to the team with no member receipts, which only the
        bound Supervisor's inbox shows through its exact payload shape. A missing Supervisor is a finding.
        """
        from app.models.database import AgentTeamPreset
        from app.services.operations_health_service import record_uncovered_notice

        preset_id, ceiling = scope.preset_id, scope.max_item_effort_minutes
        limit, used = item.effort_limit_minutes, item.effort_extension_minutes
        supervisor = await db.scalar(select(AgentTeamPreset.supervisor_actor_id).where(AgentTeamPreset.id == preset_id))
        if supervisor is None:
            return await record_uncovered_notice(db, preset_id, "effort_ceiling_reached")
        key = f"github-effort-ceiling:{item.id}:{item.dispatch_nonce}:operator"
        if await db.scalar(select(MailMessage.id).where(MailMessage.delivery_key == key)) is not None:
            return False
        notice = MailMessage(
            kind="message", sender_type="system", audience_type="team_preset", audience_id=str(preset_id),
            subject="Effort ceiling reached",
            body_markdown=(
                f"Issue #{item.issue_number}: the Leader asked to extend the effort limit by {asked} minutes. With the "
                f"{requested - asked} minutes already past the limit, the step needs {requested} minutes of room, beyond "
                f"the scope ceiling of {ceiling} minutes (limit {limit}, extensions so far {used}, {room} minutes of "
                "room left). The Leader extends within the ceiling; beyond it, the Supervisor decides: raise the "
                "scope's max_item_effort_minutes, split the issue, or stop the work. This notice grants no extension."),
            payload={"notice": "effort_ceiling_reached", "work_item_id": item.id, "issue_number": item.issue_number,
                     "limit_minutes": limit, "extension_minutes": used, "ceiling_minutes": ceiling,
                     "requested_minutes": requested, "supervisor_actor_id": supervisor},
            delivery_key=key,
        )
        db.add(notice)
        await decision_waits.record_ceiling_wait_started(
            db, notice, item_id=item.id, leader_member_id=leader_member_id, launch_id=item.launch_id,
            source="github_effort_limit_service.extend")
        return True

    @staticmethod
    def _total_changed(recorded: int) -> EffortLimitError:
        return EffortLimitError("effort_extension_total_changed", message=(
            f"The recorded extension total is {recorded} minutes, not the expected total. Read the item's effort "
            f"again and decide from the current total."))

    @staticmethod
    def _result(item: GithubWorkItem) -> dict:
        return {
            "work_item_id": item.id, "limit_minutes": item.effort_limit_minutes,
            "extension_minutes": item.effort_extension_minutes,
            "effective_limit_minutes": item.effort_limit_minutes + item.effort_extension_minutes,
            # A repeated call is now refused by the expected total, so a result is always a fresh grant.
            "decided_at": item.effort_extension_decided_at, "repeated": False,
        }


effort_limit_service = GithubEffortLimitService()
