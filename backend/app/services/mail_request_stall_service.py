"""Bounded, read-only view of explicit requests that an idle team member has not answered (#752).

The signal is a pending ``context_request`` or ``handoff`` addressed to a member of the team. Prose is
never classified. A plain message that asks for something carries no request marker and is not covered.

A request is reported only when all of these hold at observation time:
  * it is a root request (``thread_root_id`` is null), still ``pending``, and not an approval request;
  * it is at least ``mail_request_unanswered_seconds`` old (equal counts);
  * its addressee's native state is ``idle`` (working is active; stopped and unknown are not proven);
  * the addressee sent no ``message`` or ``answer`` in the request's canonical thread after it.

The view is complete only when nothing was truncated or left unproven. It uses the first applicable
reason in ``REASON_PRIORITY``. Older nested pending requests make the view ambiguous because a plain
reply cannot clear them.
"""
from __future__ import annotations

import asyncio
import inspect
from datetime import datetime, timezone

from sqlalchemy import Integer, and_, exists, func, or_, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import aliased
from sqlalchemy.sql.functions import FunctionElement

from app.config import settings
from app.models.database import AgentTeamPreset, MailExternalActor, MailMessage, MailTeamMember
from app.models.schemas import MAIL_REQUEST_KINDS, UnansweredRequestItem, UnansweredRequestView
from app.services.factory_audit_service import sanitize_text
from app.services.session_recovery import is_query_defect

CANDIDATE_LIMIT = 64          # unresolved candidates evaluated; a 65th unresolved one means "more than we evaluate"
CANDIDATE_PAGE = CANDIDATE_LIMIT + 1    # roots per keyset page; paging continues past answered roots
ENTRY_LIMIT = 16
REPLY_QUERY_LIMIT = 33        # per candidate; reaching it without a match is a sentinel, not "no reply"
REPLY_ROW_BUDGET = 256        # total reply rows read in one observation
ANCESTRY_READ_BUDGET = 512    # total ancestry reads in one observation
MAX_ANCESTRY_HOPS = 32
NATIVE_INPUT_ROWS = 256      # the native input read bound the fence is checked with
SNAPSHOT_ATTEMPTS = 3        # coherent-snapshot attempts before the read fails closed
REASON_PRIORITY = ("candidate_limit", "stall_timeout", "inputs_changing", "fence_changed", "native_unknown",
                   "ambiguous_legacy_request", "reply_scan_limit", "entry_limit")


class _LinkedItem(FunctionElement):
    """The work item id of a payload when it is a positive JSON integer, or NULL."""

    type = Integer()
    inherit_cache = True


@compiles(_LinkedItem)
def _linked_item(element, compiler, **kw):
    payload = compiler.process(element.clauses, **kw)
    value = f"json_extract({payload}, '$.work_item_id')"
    return f"CASE WHEN json_type({payload}, '$.work_item_id') = 'integer' AND {value} > 0 THEN {value} END"


@compiles(_LinkedItem, "postgresql")
def _linked_item_postgresql(element, compiler, **kw):
    payload = compiler.process(element.clauses, **kw)
    value = f"({payload} ->> 'work_item_id')"
    return (f"CASE WHEN json_typeof({payload} -> 'work_item_id') = 'number' AND {value} ~ '^[1-9][0-9]*$' "
            f"THEN {value}::numeric END")


class _IncoherentRead(ValueError):
    """A native observation that could not be shown to come from one unchanged database state."""


_UNSET = object()    # an omitted baseline; None means the early capture FAILED and is untrusted


def _naive_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


class MailRequestStallService:
    deadline_seconds = 5.0

    # -- native activity (read only) ---------------------------------------------------------------

    async def _native_states(self, db, preset_id) -> tuple[dict[int, str], bool, dict]:
        """Slot states and the refreshed fence supplied by the native observer.

        The observer already marks a changed slot unknown. Revalidate the input fence for the addressees
        whose state was used, since unrelated working slots do not determine the mail view.
        """
        from app.services.agent_activity_service import observe_team

        fence: dict = {}
        native = await observe_team(db, preset_id, include_agent_status=False, persist_identities=False,
                                    max_input_rows=256, input_fence=fence, record_input_waits=False)
        return {entry.slot_id: entry.state for entry in native.slots}, True, dict(fence)

    @staticmethod
    def failure_reason(error):
        if isinstance(error, TimeoutError):
            return "stall_timeout"
        if isinstance(error, _IncoherentRead):
            return "inputs_changing"
        return "native_unknown"

    async def capture_baseline(self, db, preset_id, deadline, *, work_item_id=None):
        """Capture the early binding fence within the caller's absolute budget."""
        try:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError
            scoped = {"work_item_id": work_item_id} if work_item_id is not None else {}
            return await asyncio.wait_for(self._coherent_snapshot(db, preset_id, **scoped), timeout=remaining), None
        except (TimeoutError, OSError, ValueError, DBAPIError) as error:
            if is_query_defect(error):
                raise
            if db.in_transaction():
                await db.rollback()
            return None, self.failure_reason(error)

    async def projection(self, db, preset_id, *, now: datetime | None = None) -> UnansweredRequestView:
        """The view for a caller that holds no observation of its own (the Supervisor check-in)."""
        # One absolute deadline, taken before the native phase, covers the native and the mail phase.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.deadline_seconds
        # The baseline is taken BEFORE the native phase. A failed capture is None (untrusted); it is
        # never replaced by a later one.
        baseline, failure = await self.capture_baseline(db, preset_id, deadline)
        try:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError
            states, ok, fence = await asyncio.wait_for(self._native_states(db, preset_id), timeout=remaining)
        except (TimeoutError, OSError, ValueError, DBAPIError) as error:
            if is_query_defect(error):
                raise
            if db.in_transaction():
                await db.rollback()
            states, ok, fence = {}, False, None
            failure = failure or self.failure_reason(error)
        return await self.observe(db, preset_id, now=now or datetime.now(timezone.utc),
                                  native_states=states, native_ok=ok, deadline=deadline, native_fence=fence,
                                  native_baseline=baseline, native_failure=failure)

    # -- the view ----------------------------------------------------------------------------------

    async def observe(self, db, preset_id, *, now: datetime, native_states: dict[int, str],
                      native_ok: bool, deadline: float | None = None,
                      native_fence: dict | None = None, native_baseline=_UNSET,
                      native_failure: str | None = None, work_item_id: int | None = None) -> UnansweredRequestView:
        """``deadline`` is an absolute monotonic loop time; omitted, the view gets its own full budget.

        ``native_fence`` is the native input fence the states were observed against. When given, it is
        compared with the current inputs of relevant addressees after all mail reads.
        ``native_baseline`` is a coherent snapshot taken before the native phase: omitted, one is taken at
        the start of the view; None means the caller's early capture failed, which is never replaced.
        """
        loop = asyncio.get_running_loop()
        limit = loop.time() + self.deadline_seconds if deadline is None else deadline
        try:
            remaining = limit - loop.time()
            if remaining <= 0:
                raise TimeoutError
            scoped = {"work_item_id": work_item_id} if work_item_id is not None else {}
            return await asyncio.wait_for(
                self._observe(db, preset_id, _naive_utc(now), native_states, native_ok, native_fence,
                                native_baseline, native_failure, **scoped),
                timeout=remaining)
        except (TimeoutError, OSError, ValueError, DBAPIError) as error:
            if is_query_defect(error):
                raise
            if db.in_transaction():
                await db.rollback()
            return UnansweredRequestView(items=[], complete=False, reason=self.failure_reason(error))

    @staticmethod
    def request_scope_filter(work_item_id):
        linked_item = _LinkedItem(MailMessage.payload)
        # Older requests without a proven item link can still affect the team.
        return or_(linked_item.is_(None), linked_item == work_item_id)

    @classmethod
    def _request_filters(cls, preset_id, work_item_id=None):
        return (
            MailTeamMember.team_preset_id == preset_id,
            MailMessage.kind.in_(MAIL_REQUEST_KINDS),
            MailMessage.request_status == "pending",
            # Approval requests have their own window and timeout flow.
            MailMessage.payload["approval_request_id"].as_string().is_(None),
            *((cls.request_scope_filter(work_item_id),) if work_item_id is not None else ()),
        )

    async def request_fence(self, db, preset_id, work_item_id):
        reply = aliased(MailMessage)
        last_reply = select(func.max(reply.id)).where(
            reply.thread_root_id == MailMessage.id, reply.sender_member_id == MailMessage.recipient_member_id,
            reply.id > MailMessage.id, reply.kind.in_(("message", "answer")),
            reply.payload["resolves_request_id"].as_string().is_(None),
        ).scalar_subquery()
        rows = await db.execute(select(MailMessage.id, MailMessage.recipient_member_id,
            MailMessage.payload["work_item_id"].as_string(), last_reply)
            .join(MailTeamMember, MailTeamMember.id == MailMessage.recipient_member_id)
            .where(*self._request_filters(preset_id, work_item_id))
            .order_by(MailMessage.id).limit(ANCESTRY_READ_BUDGET + 1))
        return tuple(rows)

    async def _candidates(self, db, preset_id, after=None, *, work_item_id=None):
        """One keyset page of pending roots, oldest first, strictly after the cursor ``after``.

        ``after`` is the (created_at, id) of the last root of the previous page. Returns the rows and
        whether the page was full (more roots may follow).
        """
        reply = aliased(MailMessage)
        query = (
            select(MailMessage.id, MailMessage.kind, MailMessage.created_at, MailMessage.recipient_member_id,
                   MailMessage.sender_member_id, MailMessage.sender_actor_id,
                   MailTeamMember.display_name.label("recipient_name"),
                   MailTeamMember.team_slot_id.label("slot_id"), MailTeamMember.updated_at.label("member_updated"))
            .join(MailTeamMember, MailTeamMember.id == MailMessage.recipient_member_id)
            .where(*self._request_filters(preset_id, work_item_id), MailMessage.thread_root_id.is_(None),
                   # A plain reply by the addressed member in the request's own thread answers it.
                   # An answer that names another request (reserved resolves_request_id) does not.
                   ~exists().where(reply.sender_member_id == MailMessage.recipient_member_id,
                                   reply.thread_root_id == MailMessage.id, reply.id > MailMessage.id,
                                   reply.kind.in_(("message", "answer")),
                                   reply.payload["resolves_request_id"].as_string().is_(None))))
        if after is not None:
            created_at, last_id = after
            query = query.where(or_(MailMessage.created_at > created_at,
                                    and_(MailMessage.created_at == created_at, MailMessage.id > last_id)))
        rows = (await db.execute(query.order_by(MailMessage.created_at.asc(), MailMessage.id.asc())
                                 .limit(CANDIDATE_PAGE))).all()
        return rows, len(rows) >= CANDIDATE_PAGE

    async def _nested_ambiguous(self, db, preset_id, now, threshold_seconds, *, work_item_id=None) -> bool:
        from datetime import timedelta

        found = await db.scalar(
            select(MailMessage.id)
            .join(MailTeamMember, MailTeamMember.id == MailMessage.recipient_member_id)
            .where(*self._request_filters(preset_id, work_item_id), MailMessage.thread_root_id.is_not(None),
                   MailMessage.created_at <= now - timedelta(seconds=threshold_seconds))
            .limit(1))
        return found is not None

    async def _signatures(self, db, member_ids):
        if not member_ids:
            return {}
        rows = (await db.execute(
            select(MailTeamMember.id, MailTeamMember.team_slot_id, MailTeamMember.team_preset_id,
                   MailTeamMember.updated_at).where(MailTeamMember.id.in_(member_ids)))).all()
        return {row.id: tuple(row)[1:] for row in rows}

    @staticmethod
    def _reply_probe(parent_id, request_id, limit):
        """One probe of a thread: the children of ``parent_id`` after the request, in id order.

        A single range of the thread_root_id index in rowid order: no sort, no scan of the table.
        """
        return (select(MailMessage.id, MailMessage.kind, MailMessage.sender_member_id,
                       MailMessage.payload["resolves_request_id"].as_string().label("resolves"))
                .where(MailMessage.thread_root_id == parent_id, MailMessage.id > request_id)
                .order_by(MailMessage.id.asc()).limit(limit))

    async def _legacy_reply_clears(self, db, candidate, rows_left, cache, counter):
        """(cleared, proven, rows used) for a reply by the addressee anywhere in the request's own thread.

        The thread is descended breadth first through the thread_root_id index, one probe per parent, up
        to MAX_ANCESTRY_HOPS levels, so the work depends on the thread and not on the sender's other
        rows. Every probe is charged BEFORE it runs: one read against ANCESTRY_READ_BUDGET (``counter``)
        and its rows against REPLY_ROW_BUDGET (``rows_left``); its LIMIT never exceeds the remaining row
        capacity, and a probe that returns its whole limit (the per-probe cap, or the capacity) is not a
        proof of absence. Proven means the absence of a reply was established inside every bound.
        """
        used, frontier = 0, [candidate.id]
        for _level in range(MAX_ANCESTRY_HOPS):
            following = []
            for parent in frontier:
                capacity = rows_left - used
                if capacity <= 0 or counter[0] + 1 > ANCESTRY_READ_BUDGET:
                    return False, False, used
                counter[0] += 1
                limit = min(REPLY_QUERY_LIMIT, capacity)
                rows = (await db.execute(self._reply_probe(parent, candidate.id, limit))).all()
                used += len(rows)
                for row in rows:
                    # A keyed answer resolves another request: it never clears this one (F1).
                    if (row.sender_member_id == candidate.recipient_member_id and row.resolves is None
                            and row.kind in ("message", "answer")):
                        return True, True, used
                    following.append(row.id)
                if len(rows) >= limit:        # the per-probe cap or the remaining capacity: not a proof
                    return False, False, used
            frontier = following
            if not frontier:
                return False, True, used
        return False, False, used             # still descending after MAX_ANCESTRY_HOPS levels

    async def _names(self, db, candidates):
        member_ids = {row.sender_member_id for row in candidates if row.sender_member_id is not None}
        actor_ids = {row.sender_actor_id for row in candidates if row.sender_actor_id is not None}
        members = dict((await db.execute(select(MailTeamMember.id, MailTeamMember.display_name)
                                         .where(MailTeamMember.id.in_(member_ids)))).all()) if member_ids else {}
        actors = dict((await db.execute(select(MailExternalActor.id, MailExternalActor.display_name)
                                        .where(MailExternalActor.id.in_(actor_ids)))).all()) if actor_ids else {}
        return members, actors

    @staticmethod
    def _clean(value: str | None, fallback: str) -> str:
        cleaned = sanitize_text(value or "", limit=80).strip()
        return (cleaned or fallback)[:80]

    async def _pinned_driver(self, db):
        """The physical (driver) connection the session is using."""
        connection = await db.connection()
        return (await connection.get_raw_connection()).driver_connection

    async def _postgresql_snapshot(self, db, preset_id):
        """The same proof on PostgreSQL: a read-only REPEATABLE READ transaction reads one committed snapshot.

        It has a short session of its own. On PostgreSQL each earlier read of the caller's session has a transaction
        open, and that one stays as it is: to end it would expire the caller's objects.
        """
        from app.services.agent_activity_service import _team_inputs

        async with AsyncSession(db.bind) as own:
            await own.connection(execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True})
            # The driver opens the transaction with the first statement. SHOW does that and takes no snapshot yet.
            await own.execute(text("SHOW transaction_isolation"))
            driver, identity = await self._pinned_driver(own), {}
            entries = await _team_inputs(own, preset_id, NATIVE_INPUT_ROWS, identity=identity)
            # Look at the transaction first: the query for the isolation would open a new one.
            pinned = await self._pinned_driver(own) is driver and driver.is_in_transaction()
            isolation = await own.scalar(text("SELECT current_setting('transaction_isolation')"))
            if not pinned or isolation != "repeatable read":
                raise _IncoherentRead("the observation was not pinned to one read transaction")
            return {entry[0]: entry for entry in entries}, identity

    async def _coherent_snapshot(self, db, preset_id, *, work_item_id=None):
        """(native inputs by slot, identity by slot) proven to come from one unchanged database state.

        An attempt runs on one pinned physical connection that holds no open transaction (an open
        transaction can pin an old snapshot, whatever the data version says), and is accepted only if
        PRAGMA data_version is the same before and after the builder: that value changes if and only if
        another connection committed in between. Three attempts, then it fails closed.
        PostgreSQL has another proof: see _postgresql_snapshot.
        """
        from app.services.agent_activity_service import _team_inputs

        parameters = inspect.signature(_team_inputs).parameters
        if "identity" not in parameters and not any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
            # A builder that cannot report identity cannot prove it: fail closed.
            raise _IncoherentRead("the native input builder does not report identity")
        if db.get_bind().dialect.name == "postgresql":
            return await self._postgresql_snapshot(db, preset_id)
        if work_item_id is not None:
            # A short SQLite read transaction gives all native queries one committed snapshot.
            # Independent progress commits do not invalidate it. Relevant binding changes are
            # still compared against a fresh snapshot after the observation.
            driver = await self._pinned_driver(db)
            if driver.in_transaction:
                raise _IncoherentRead("an open transaction can pin an old snapshot")
            identity: dict = {}
            await db.execute(text("BEGIN"))
            try:
                entries = await _team_inputs(db, preset_id, NATIVE_INPUT_ROWS, identity=identity)
                if await self._pinned_driver(db) is not driver or not driver.in_transaction:
                    raise _IncoherentRead("the observation was not pinned to one read transaction")
                return {entry[0]: entry for entry in entries}, identity
            finally:
                await db.rollback()
        for _attempt in range(SNAPSHOT_ATTEMPTS):
            driver = await self._pinned_driver(db)
            if driver.in_transaction:
                raise _IncoherentRead("an open transaction can pin an old snapshot")
            before = await db.scalar(text("PRAGMA data_version"))
            identity: dict = {}
            entries = await _team_inputs(db, preset_id, NATIVE_INPUT_ROWS, identity=identity)
            closing = await self._pinned_driver(db)
            after = await db.scalar(text("PRAGMA data_version"))
            if closing is not driver or closing.in_transaction:
                raise _IncoherentRead("the observation was not pinned to one connection")
            if before is not None and before == after:
                return {entry[0]: entry for entry in entries}, identity
        raise _IncoherentRead("the native inputs kept changing")

    async def _revalidate(self, db, preset_id, rows, native_fence, baseline, relevant_slots, **scoped):
        """Entries still proven by ONE fresh coherent snapshot, and the reasons for dropping the rest.

        The snapshot is the last read of the view. Each entry needs: its addressee is the snapshot's
        current member of the slot, the slot's identity (member and sessions) equals the baseline's,
        and, when a fence was passed, the snapshot's native inputs equal its slot's observed inputs.
        """
        if not relevant_slots:
            return [], set()
        inputs, identity = await self._coherent_snapshot(db, preset_id, **scoped)
        changed = {slot_id for slot_id in relevant_slots
                   if identity.get(slot_id) != baseline[1].get(slot_id)
                   or (native_fence is not None and inputs.get(slot_id) != native_fence.get(slot_id))}
        return [row for row in rows if row.slot_id not in changed], {"fence_changed"} if changed else set()

    async def _observe(self, db, preset_id, now, native_states, native_ok,
                       native_fence=None, native_baseline=_UNSET, native_failure=None,
                       work_item_id=None) -> UnansweredRequestView:
        scoped = {"work_item_id": work_item_id} if work_item_id is not None else {}
        preset = await db.get(AgentTeamPreset, preset_id, populate_existing=True)
        override = preset.mail_request_unanswered_seconds if preset is not None else None
        threshold = override if override is not None else settings.mail_request_unanswered_seconds
        page, more = await self._candidates(db, preset_id, **scoped)
        reasons: set[str] = {native_failure} if native_failure else set()
        if await self._nested_ambiguous(db, preset_id, now, threshold, **scoped):
            reasons.add("ambiguous_legacy_request")
        before = dict(await self._signatures(db, {row.recipient_member_id for row in page}))
        # None is a failed early capture: untrusted, and never replaced by a baseline taken now.
        baseline = (await self._coherent_snapshot(db, preset_id, **scoped)) if native_baseline is _UNSET else native_baseline

        # Candidates are examined oldest first, page after page. A root proven answered is dropped: it is
        # neither evaluated nor counted. Every other examined root is unresolved, and the first
        # CANDIDATE_LIMIT of them are evaluated; one more means more than we evaluate.
        proven, cache, counter, rows_left, unresolved = [], {}, [0], REPLY_ROW_BUDGET, 0
        relevant_slots = set()
        examining = True
        while examining and page:
            for row in page:
                if counter[0] + 1 > ANCESTRY_READ_BUDGET:
                    reasons.add("candidate_limit")    # history beyond the shared budget was not examined
                    examining = False
                    break
                counter[0] += 1                       # examining a candidate is one read, charged first
                found = []                            # (reason, proven) once this candidate is unresolved
                if (now - row.created_at).total_seconds() < threshold:
                    found.append((None, False))
                elif baseline is None or baseline[1].get(row.slot_id, (None,))[0] != row.recipient_member_id:
                    # No trusted baseline, or the slot's native state describes another member.
                    found.append(("native_unknown", False))
                else:
                    relevant_slots.add(row.slot_id)
                    state = native_states.get(row.slot_id) if native_ok and row.slot_id is not None else None
                    if state == "working":
                        found.append((None, False))
                    elif state != "idle":
                        found.append(("native_unknown", False))    # stopped, unknown, missing binding, failed read
                    else:
                        cleared, is_proven, used = await self._legacy_reply_clears(db, row, rows_left, cache, counter)
                        rows_left -= used
                        if cleared:
                            continue
                        found.append((None if is_proven else "reply_scan_limit", is_proven))
                if unresolved >= CANDIDATE_LIMIT:
                    reasons.add("candidate_limit")    # the sentinel: not evaluated
                    examining = False
                    break
                unresolved += 1
                reason, is_proven = found[0]
                if reason:
                    reasons.add(reason)
                if is_proven:
                    proven.append(row)
            else:
                if not more:
                    break
                last = page[-1]
                page, more = await self._candidates(db, preset_id, (last.created_at, last.id), **scoped)
                for member_id, signature in (await self._signatures(
                        db, {row.recipient_member_id for row in page})).items():
                    before.setdefault(member_id, signature)
                continue
            break

        # A binding that changed during the reads is not a stable observation.
        after = await self._signatures(db, {row.recipient_member_id for row in proven})
        stable = []
        for row in proven:
            if after.get(row.recipient_member_id) != before.get(row.recipient_member_id):
                reasons.add("fence_changed")
                continue
            stable.append(row)

        # Names are read first; the revalidation is the last read before the entries are built.
        members, actors = await self._names(db, stable)
        if baseline is None:
            stable, dropped = [], {native_failure or "native_unknown"}
        else:
            stable, dropped = await self._revalidate(db, preset_id, stable, native_fence, baseline, relevant_slots,
                                                     **scoped)
        reasons |= dropped
        omitted = max(0, len(stable) - ENTRY_LIMIT)
        if omitted:
            reasons.add("entry_limit")
        shown = stable[:ENTRY_LIMIT]
        items = []
        for row in shown:
            seconds = max(0, int((now - row.created_at).total_seconds()))
            requester = (self._clean(members.get(row.sender_member_id), "a team member")
                         if row.sender_member_id is not None
                         else self._clean(actors.get(row.sender_actor_id), "an external actor"))
            recipient = self._clean(row.recipient_name, "a team member")
            label = "handoff" if row.kind == "handoff" else "request"
            items.append(UnansweredRequestItem(
                request_id=row.id, kind=row.kind, requester=requester, recipient=recipient,
                requested_at=row.created_at.replace(tzinfo=timezone.utc), unanswered_seconds=seconds,
                threshold_seconds=threshold,
                text=f"{recipient} has not answered {requester}'s {label} for {seconds // 60} min."))
        reason = next((word for word in REASON_PRIORITY if word in reasons), None)
        return UnansweredRequestView(items=items, complete=reason is None, reason=reason, omitted_count=omitted)


mail_request_stall_service = MailRequestStallService()
