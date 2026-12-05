"""#1417 (#1245 part 2): attempt windows and the waiting-on-someone and active collectors.

Read-only. Each dispatch attempt of a team's items becomes an ``AttemptWindow`` and ``StageInterval``s for
``retro_stage_engine.breakdown``: waiting on someone and active (#1417), and process (#1418). The snapshot section
is #1419.

The rules are the Supervisor's design answers on #1245 and the approved plan (2026-11-27):
- An attempt is a ``work_lifecycle`` dispatched event, named by its launch key. Its window runs from the previous
  attempt's end (the first attempt's from its dispatch, #1565, labelled) to its merge fact (an untimed one at its
  record time, #1565), its failed event, the next dispatch or ``as_of``.
- The ledger never holds a nonce. A nonce maps to a launch only on persisted evidence: the item row's current nonce
  and launch, or an audit event whose revision row holds the nonce and whose attempt key names that revision and
  launch. Missing or conflicting evidence leaves every row of the nonce unattributed; nothing is placed by its time.
- Effort and pause waits carry neither a nonce nor a launch key, so they fall in the attempt containing their start.
- Mail and input waits (Q4) go to the one open attempt whose owner sent the request; otherwise they are unattributed.
- Every interval is clipped to its attempt's window, and the part outside it is unattributed.
- Everything, attributed or not, is clipped to the campaign period ``[campaign_start, as_of]``; what lies wholly
  outside it is left out, and an attempt that ended before the campaign is not shown (V1 review 431).
- A head is a (PR, SHA) pair; a changes-required verdict, on the PR or on a revision, ends at a different commit.
- Process (#1418): each required check run on a watched head of the scope's own repository (a reused scope id keeps
  another repository's history), per repository and check name, from its queue start
  (Actions' job creation, else its start; for an Actions job, its workflow run's first job on that head, #1565) to its
  completion. Review per verifier runs from an exact-head binding, revision submission or review notice to the
  first matching verdict. A verdict without a recorded start leaves a coverage gap.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import inspect, or_, select
from sqlalchemy.orm import aliased

from app.models.database import (
    FactoryAuditEvent,
    FactoryContextKey,
    GithubApprovalRequest,
    GithubAttemptScopeRevision,
    GithubCheckRunHistory,
    GithubCommitStatusHistory,
    GithubHeadReview,
    GithubOwnerObservationPause,
    GithubRequiredCheckRecipient,
    GithubRequiredCheckWatch,
    GithubRevisionReview,
    GithubWorkItem,
    MailMessage,
    OperationsFinding,
    TeamGithubScope,
)
from app.services import factory_audit_service as audit
from app.services.github_check_observation import ACTIONS_APP_ID
from app.services.retro_ci_status import RequiredRunKey, StatusRun, status_actor, status_runs
from app.services.retro_stage_engine import AttemptWindow, StageInterval, WaitFacts

# #1565 (the Director's decision for 4.4.1): an item's time starts at its first dispatch. Time before it, the backlog
# queue behind the dispatch limit, is not item time, so the first window has no "waiting for dispatch".
FIRST_LABEL = "from the first dispatch; time before it is not item time"
CAMPAIGN_START_LABEL = "from the campaign start; the attempt began before it"
DISPATCH_BASIS = "from the previous attempt's end to the next dispatch; time before the first dispatch is not item time"
ITEM_WAITS = ("decision", "effort", "ceiling", "hold", "pause", "provider")
CORRECTION_KINDS = frozenset({"continuation", "scope_amendment"})  # #1496: requests that can be correction batches
SMALL_CORRECTION_PATHS = 2  # a configurable default: paths a small batch adds to the preceding approved path set
TEAM_WAITS = ("mail", "input")


@dataclass(frozen=True)
class Unattributed:
    source: str  # a stage, or the table of a nonce-linked row
    item_id: int | None
    start: datetime | None
    end: datetime | None
    # attempt_unproven, attempt_conflict, attempt_not_recorded, request_not_recorded, outside_attempts,
    # before_attempt_start, after_attempt_end, no_open_attempt, several_open_attempts
    reason: str


@dataclass
class CollectedAttempt:
    item_id: int
    launch_attempt: str
    dispatched_at: datetime
    window: AttemptWindow
    intervals: list[StageInterval] = field(default_factory=list)
    owner_member_id: int | None = None
    opened_at: datetime | None = None  # the window's start before the campaign clip, for lookups at a wait's start
    placed_required_runs: set[RequiredRunKey] = field(default_factory=set)
    # #1497: when the attempt reached its effort limit or ceiling (its first effort or ceiling wait), and its recorded
    # factory-caused spans (source, start, end) within its window, apart from the stage intervals
    limit_reached_at: datetime | None = None
    factory_spans: list[tuple[str, datetime, datetime]] = field(default_factory=list)
    # #1565 audit A2: the attempt's changes-required verdicts in its shown window, exact-head and revision reviews
    changes_required: int = 0
    reviews: list[CollectedReview] = field(default_factory=list)


@dataclass(frozen=True)
class CollectedReview:
    pr_number: int
    head_sha: str
    at: datetime
    verdict: str
    cause: str | None


@dataclass
class TeamAttempts:
    attempts: list[CollectedAttempt] = field(default_factory=list)
    unattributed: list[Unattributed] = field(default_factory=list)
    # #1419: each collected item's (repository, issue), read in the same query as the items themselves
    item_identity: dict[int, tuple[str, int]] = field(default_factory=dict)
    # items whose lifetime changed while they were read (V1 review 121): dropped, never another lifetime's evidence
    unstable_items: set[int] = field(default_factory=set)
    # #1569: each item's admission (its row's creation) and its first dispatch by ``as_of``, shown or not. A row
    # without a lifetime key was never dispatched: the dispatcher allocates the key at the first dispatch
    item_created: dict[int, datetime] = field(default_factory=dict)
    item_scope: dict[int, int] = field(default_factory=dict)  # #1852: each item's scope, for its dispatch limit
    first_dispatched: dict[int, datetime] = field(default_factory=dict)
    review_gaps: dict[int, set[str]] = field(default_factory=dict)
    review_timing_gaps: dict[int, set[str]] = field(default_factory=dict)


def _naive(value: datetime | None) -> datetime | None:
    return value.astimezone(UTC).replace(tzinfo=None) if value is not None and value.tzinfo else value


def _review_time_at_cutoff(review, period: tuple[datetime, datetime]) -> datetime | None:
    start, cutoff = period
    at = _naive(review.created_at)
    ended = _naive(review.ended_at)
    if not start <= at <= cutoff or review.status == "withdrawn" and (ended is None or ended <= cutoff):
        return None
    return at


def _when(event: FactoryAuditEvent) -> datetime:
    return _naive(event.fact_time or event.occurred_at)


def _lose(out: TeamAttempts, period, source: str, item_id: int | None, start: datetime | None, end: datetime | None,
          reason: str) -> None:
    """An unattributed span, clipped to the campaign period; one wholly outside it is left out."""
    low, high = period
    start, end = max(start or low, low), high if end is None else min(end, high)
    if start < end:
        out.unattributed.append(Unattributed(source, item_id, start, end, reason))


def _place(out: TeamAttempts, period, attempt: CollectedAttempt, group: str, stage: str, actor: str,
           start: datetime, end: datetime | None, wait: WaitFacts | None = None) -> None:
    """Clip to the period and the attempt's window; an unended interval runs to ``as_of``, the rest is unattributed."""
    end = period[1] if end is None else min(end, period[1])  # what precedes the campaign is dropped by _lose
    if end <= start:
        return
    window = attempt.window
    if start < window.start:
        _lose(out, period, stage, attempt.item_id, start, min(end, window.start), "before_attempt_start")
    if end > window.end:
        _lose(out, period, stage, attempt.item_id, max(start, window.end), end, "after_attempt_end")
    if max(start, window.start) < min(end, window.end):
        attempt.intervals.append(StageInterval(group, stage, actor, max(start, window.start), min(end, window.end),
                                               wait))


def _ends(events) -> dict[str, datetime]:
    ends: dict[str, datetime] = {}
    for event in events:
        if event.event_kind.endswith("_wait_ended") and event.operation_id:
            ends[event.operation_id] = min(ends.get(event.operation_id, _when(event)), _when(event))
    return ends


def _outcomes(events, as_of: datetime) -> dict[str, str]:
    """Each wait's recorded outcome, by its end event's operation, as known at ``as_of`` (V1 review 523)."""
    return {event.operation_id: (event.after_values or {}).get("wait_outcome") for event in events
            if event.event_kind.endswith("_wait_ended") and event.operation_id and _when(event) <= as_of}


def _wait_facts(request, recorded_kind: str | None, outcome: str | None, reviews: list, revisions: dict,
                as_of: datetime, initial_plans: list | None = None) -> WaitFacts:
    """#1496: a correction batch is a continuation or scope amendment whose item's latest exact-head or revision
    verdict before it required changes. It is small when its path set, approved at ``as_of``, adds 2 or fewer paths
    to the preceding approved revision's set. The kind is the one the wait recorded at its start (an amendment's
    request is stored as a continuation), else the request's. A batch whose approval, revision or path baseline isn't
    established at ``as_of`` is ``unknown``; one rejected or withdrawn has no approved path set (V1 review 523)."""
    kind = recorded_kind or (request.request_kind if request is not None else None)
    if request is None or not kind:
        return WaitFacts(None, outcome, "unknown")
    created = _naive(request.created_at)
    before = sorted((_naive(r.created_at), r.id, r.verdict) for r in reviews if _naive(r.created_at) < created)
    if kind not in CORRECTION_KINDS or not before or before[-1][2] != "changes_required":
        return WaitFacts(kind, outcome, "other")
    if request.decided_at is None or _naive(request.decided_at) > as_of:  # whatever it became later (V1 review 527)
        return WaitFacts(kind, outcome, "unknown")
    if request.status != "approved":
        return WaitFacts(kind, outcome, "other")
    revision = revisions.get(request.scope_revision_id)
    if revision is None or revision.approved_at is None or _naive(revision.approved_at) > as_of:
        return WaitFacts(kind, outcome, "unknown")
    base = _approved_baseline(revision, revisions.values(), as_of, initial_plans or [])
    if base is None:
        return WaitFacts(kind, outcome, "unknown")
    added = set(revision.allowed_paths or ()) - base
    return WaitFacts(kind, outcome, "small" if len(added) <= SMALL_CORRECTION_PATHS else "other")


def _approved_baseline(revision, revisions, as_of: datetime, initial_plans: list) -> set[str] | None:
    """The preceding approved path set: the amendment's recorded copy, or else the attempt's (same nonce) latest
    earlier revision approved at ``as_of``, or else, for the first continuation, the attempt's initial plan approved
    at ``as_of`` with structured paths (V1 review 527). Revision numbers are unique per nonce. None when none is."""
    if revision.amendment_base_paths:
        return set(revision.amendment_base_paths)
    earlier = [r for r in revisions if r.dispatch_nonce == revision.dispatch_nonce and r.revision < revision.revision
               and r.approved_at is not None and _naive(r.approved_at) <= as_of]
    preceding = max(earlier, key=lambda r: r.revision, default=None)
    if preceding is not None:
        return set(preceding.allowed_paths) if preceding.allowed_paths else None
    plans = [paths for nonce, decided, paths in initial_plans if nonce == revision.dispatch_nonce and decided <= as_of]
    return set(plans[0]) if len(plans) == 1 and plans[0] else None


async def _initial_plans(db, requests) -> list[tuple[str, datetime, list[str] | None]]:
    """Each approved initial plan's nonce, decision time and structured paths, read from its request message as the
    approval service verifies them: only a message its matcher binds to the request (V1 review 530). Paths it can't
    verify or read are None."""
    from app.services.github_approval_service import (
        GithubApprovalError,
        GithubApprovalService,
    )

    plans = [r for r in requests if r.request_kind == "initial_plan" and r.status == "approved" and r.decided_at]
    ids = {r.request_message_id for r in plans if r.request_message_id}
    roots = {m.id: m for m in (await db.execute(_columns(MailMessage).where(MailMessage.id.in_(ids)))).all()} if ids else {}

    def paths(plan, root) -> list[str] | None:
        if root is None or not GithubApprovalService.matches_linked_request_message(
                plan, root, delivery_key=f"github-approval:{plan.id}:request"):
            return None
        try:
            return GithubApprovalService.linked_initial_plan_paths(root)
        except GithubApprovalError:
            return None
    return [(r.dispatch_nonce, _naive(r.decided_at), paths(r, roots.get(r.request_message_id))) for r in plans]


def _end_of(start: FactoryAuditEvent, family: str, ends: dict[str, datetime]) -> datetime | None:
    op = start.operation_id or ""
    return ends.get(op.replace(f"{family}_wait_started", f"{family}_wait_ended", 1)) if op else None


async def collect_team_attempts(db, preset_id: int, *, campaign_start: datetime, as_of: datetime,
                                team_context_key: str | None = None) -> TeamAttempts:
    """Every recorded attempt of the team's items, with its window and intervals, and what could not be attributed.

    Team-wide waits are read from ``team_context_key``'s lifetime, the current team's by default: a campaign passes
    its own, so a replacement team reusing the preset id never adds its waits to a retired campaign (#1419)."""
    campaign_start, as_of = _naive(campaign_start), _naive(as_of)
    out, period = TeamAttempts(), (campaign_start, as_of)
    item_keys = aliased(FactoryContextKey)  # each item's lifetime key, bound in the same read as its identity
    # Scalar columns, never the entity: a session already holding the item would get its cached attributes back,
    # pairing an old identity with a reused id's lifetime, and refreshing it would discard a caller's pending edit
    # (V1 review 123). Columns are read as the row is now, and the caller's entities are left untouched.
    query = (select(GithubWorkItem.id, GithubWorkItem.scope_id, GithubWorkItem.issue_number, GithubWorkItem.created_at,
                    GithubWorkItem.dispatch_nonce, GithubWorkItem.launch_id, TeamGithubScope.repo_owner,
                    TeamGithubScope.repo_name, item_keys.context_key)
             .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
             .outerjoin(item_keys, (item_keys.key_kind == "item") & (item_keys.numeric_id == GithubWorkItem.id)
                        & item_keys.retired_at.is_(None)))
    if team_context_key:  # the team lifetime's own scopes, never a replacement team reusing the preset id
        query = query.join(FactoryContextKey, (FactoryContextKey.key_kind == "team")
                           & (FactoryContextKey.numeric_id == TeamGithubScope.preset_id)
                           & (FactoryContextKey.context_key == team_context_key)
                           & FactoryContextKey.retired_at.is_(None))
    else:
        query = query.where(TeamGithubScope.preset_id == preset_id)
    rows = [(_ItemRow(r.id, r.scope_id, r.issue_number, r.created_at, r.dispatch_nonce, r.launch_id),
             r.repo_owner, r.repo_name, r.context_key) for r in (await db.execute(query.order_by(GithubWorkItem.id))).all()]
    out.item_identity = {row[0].id: (f"{row[1]}/{row[2]}".lower(), row[0].issue_number) for row in rows}
    keys = {row[0].id: row[3] for row in rows}
    out.item_created = {row[0].id: _naive(row[0].created_at) for row in rows}
    out.item_scope = {row[0].id: row[0].scope_id for row in rows}
    seen = {row[0].id: (row[0].scope_id, row[0].issue_number, row[0].created_at) for row in rows}
    every: list[CollectedAttempt] = []  # shown or not: who was open when a wait began (V1 review 434)
    # #1656: read once per team, not once per item; each item keeps only its own repository's rollbacks
    rollbacks = await _poll_rollbacks(db)
    for row in rows:
        every += await _collect_item(db, row[0], out, period, keys[row[0].id],
                                     repository=out.item_identity[row[0].id][0], rollbacks=rollbacks)

    async def same_row(item_id: int) -> bool:
        now = (await db.execute(select(GithubWorkItem.scope_id, GithubWorkItem.issue_number, GithubWorkItem.created_at)
                                .where(GithubWorkItem.id == item_id))).first()
        return now is not None and tuple(now) == seen[item_id]

    # Rows read by numeric id carry no lifetime: an item whose key changed meanwhile is dropped entirely. A first key
    # on the same row is the same lifetime's first event, so it is read under that key and checked again.
    for row in rows:
        item_id, key = row[0].id, keys[row[0].id]
        current = await audit.current_context_key(db, "item", item_id)
        if current == key:
            continue
        if key is None and current is not None and await same_row(item_id):
            every += await _collect_item(db, row[0], out, period, current,
                                         repository=out.item_identity[item_id][0], rollbacks=rollbacks)
            if await audit.current_context_key(db, "item", item_id) == current and await same_row(item_id):
                continue
        out.unstable_items.add(item_id)
    if out.unstable_items:
        out.attempts = [a for a in out.attempts if a.item_id not in out.unstable_items]
        out.unattributed = [u for u in out.unattributed if u.item_id not in out.unstable_items]
        every = [a for a in every if a.item_id not in out.unstable_items]
        for item_id in out.unstable_items:
            out.review_gaps.pop(item_id, None)
            out.review_timing_gaps.pop(item_id, None)
    team_key = team_context_key or await audit.current_context_key(db, "team", preset_id)
    events = (await db.execute(_columns(FactoryAuditEvent).where(
        FactoryAuditEvent.team_context_key == team_key, FactoryAuditEvent.team_context_key.is_not(None),
        FactoryAuditEvent.event_kind.in_([f"{f}_wait_{s}" for f in TEAM_WAITS for s in ("started", "ended")]))
        .order_by(FactoryAuditEvent.occurred_at, FactoryAuditEvent.id))).all()
    ends = _ends(events)
    for start in (e for e in events if e.event_kind.endswith("_wait_started")):
        family, values, at = start.event_kind.removesuffix("_wait_started"), start.after_values or {}, _when(start)
        owner = values.get("owner_member_id")
        open_ = [a for a in every
                 if owner is not None and a.owner_member_id == owner and a.dispatched_at <= at < a.window.end]
        if len(open_) != 1:
            _lose(out, period, family, None, at, _end_of(start, family, ends),
                  "several_open_attempts" if open_ else "no_open_attempt")
            continue
        actor = (f"member:{values['awaited_member_id']}" if values.get("awaited_member_id") is not None
                 else f"actor:{values['awaited_actor_id']}" if values.get("awaited_actor_id") is not None else "unknown")
        _place(out, period, open_[0], "waiting", family, actor, at, _end_of(start, family, ends))
    return out


_READ = object()  # _factory_spans reads the item's repository itself when the caller passes none


def _columns(model):
    """A select of the model's mapped columns. Its rows carry the entity's attribute names but are read as the rows are
    now: a session already holding one of them would get its cached, possibly stale attributes back from an entity
    select, and the snapshot cache keys on current values (V1 reviews 123 and 464). No entity is loaded or refreshed,
    so a caller's pending edit is untouched."""
    return select(*(getattr(model, column.key) for column in inspect(model).column_attrs))


@dataclass(frozen=True)
class _ItemRow:
    """The item fields the collector reads, as one row read them: no ORM entity is loaded or refreshed."""
    id: int
    scope_id: int
    issue_number: int
    created_at: datetime
    dispatch_nonce: str | None
    launch_id: int | None


async def _collect_item(db, item: _ItemRow, out: TeamAttempts, period, item_key: str | None = None, *,
                        repository: str | None, rollbacks: list):
    """``repository`` is the item's scope repository as its identity read it, lowercased as the check history records
    it, and ``rollbacks`` the team's poll rollback findings (#1656: neither is read again per attempt or item)."""
    campaign_start, as_of = period
    if item_key is None:
        return []
    events = (await db.execute(_columns(FactoryAuditEvent).where(FactoryAuditEvent.item_context_key == item_key)
                               .order_by(FactoryAuditEvent.occurred_at, FactoryAuditEvent.id))).all()

    def lifecycle(event, status):
        return event.event_kind == "work_lifecycle" and (event.after_values or {}).get("dispatch_status") == status

    # The attempts and their windows (Q1)
    boundary: dict[str, datetime] = {}
    for event in events:
        launch = (event.context_snapshot or {}).get("launch_attempt")
        # #1565: an untimed merge (the automatic merge's: GitHub's merge response has no time) ends its attempt at its
        # record, written in the merge transaction; before, only a timed merge did and the window ran to ``as_of``.
        merged = (event.event_kind == "delivery_evidence" and event.delivery_outcome == "delivered"
                  and event.fact_source == "github_pull_request_merged")
        if launch and (merged or lifecycle(event, "failed")):
            boundary[launch] = min(boundary.get(launch, _when(event)), _when(event))
    launches = [e for e in events if lifecycle(e, "dispatched") and _naive(e.occurred_at) <= as_of]
    attempts: list[CollectedAttempt] = []
    # #1565: the first window starts at the first dispatch, never at admission (``item.created_at``)
    start = _naive(launches[0].occurred_at) if launches else None
    if start is not None:
        out.first_dispatched[item.id] = start
    for n, event in enumerate(launches):
        key, dispatched = event.context_snapshot["launch_attempt"], _naive(event.occurred_at)
        following = _naive(launches[n + 1].occurred_at) if n + 1 < len(launches) else as_of
        end = max(dispatched, min(following, as_of, boundary.get(key, as_of)))
        shown = max(start, campaign_start)  # an attempt that ended before the campaign keeps its own window, unshown
        label = CAMPAIGN_START_LABEL if start < campaign_start else FIRST_LABEL if n == 0 else None
        window = AttemptWindow(shown, end, label) if (
            end > campaign_start or dispatched >= campaign_start) else AttemptWindow(start, end)
        attempt = CollectedAttempt(item.id, key, dispatched, window, opened_at=start)
        if shown < dispatched:
            attempt.intervals.append(StageInterval("waiting", "dispatch", "dispatch", window.start, dispatched))
        attempts.append(attempt)
        start = end
    out.attempts.extend(a for a in attempts if a.window.end > campaign_start or a.dispatched_at >= campaign_start)
    by_key = {a.launch_attempt: a for a in attempts}

    # Nonce to launch, on persisted evidence only
    revisions = (await db.execute(_columns(GithubAttemptScopeRevision)
                                  .where(GithubAttemptScopeRevision.work_item_id == item.id))).all()
    revisions_by_id = {r.id: r for r in revisions}
    claims: dict[str, set[str]] = defaultdict(set)
    if item.dispatch_nonce and item.launch_id is not None:
        claims[item.dispatch_nonce].add(audit.launch_attempt_key(item.id, item.launch_id))
    for event in events:
        snapshot = event.context_snapshot or {}
        launch = snapshot.get("launch_attempt")
        if (event.revision_id in revisions_by_id and launch
                and snapshot.get("attempt") == f"{launch}:revision:{event.revision_id}"):
            claims[revisions_by_id[event.revision_id].dispatch_nonce].add(launch)
    claimants: dict[str, set[str]] = defaultdict(set)
    for nonce, launches_claimed in claims.items():
        for launch in launches_claimed:
            claimants[launch].add(nonce)

    def mapped(nonce: str) -> tuple[CollectedAttempt | None, str]:
        found = claims.get(nonce, set())
        if not found:
            return None, "attempt_unproven"
        if len(found) > 1 or len(claimants[next(iter(found))]) > 1:
            return None, "attempt_conflict"
        attempt = by_key.get(next(iter(found)))
        return attempt, "attempt_not_recorded"

    requests = (await db.execute(_columns(GithubApprovalRequest).where(GithubApprovalRequest.work_item_id == item.id)
                                 .order_by(GithubApprovalRequest.created_at, GithubApprovalRequest.id))).all()
    reviews = (await db.execute(_columns(GithubHeadReview).where(GithubHeadReview.work_item_id == item.id)
                                .order_by(GithubHeadReview.created_at, GithubHeadReview.id))).all()
    watches = (await db.execute(_columns(GithubRequiredCheckWatch)
                                .where(GithubRequiredCheckWatch.work_item_id == item.id))).all()
    verdicts = (await db.execute(_columns(GithubRevisionReview).where(GithubRevisionReview.work_item_id == item.id)
                                 .order_by(GithubRevisionReview.created_at, GithubRevisionReview.id))).all()
    review_gaps: set[str] = set()
    rows: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for source, table, span in (("approval_request", requests, lambda r: (r.created_at, r.decided_at)),
                                ("head_review", reviews, lambda r: (r.created_at, r.ended_at)),
                                ("check_watch", watches, lambda r: (r.changed_at, r.completed_at))):
        for row in table:
            attempt, reason = mapped(row.dispatch_nonce)
            if attempt is None:
                _lose(out, period, source, item.id, *map(_naive, span(row)), reason)
                if source == "head_review" and _review_time_at_cutoff(row, period) is not None:
                    review_gaps.add(reason)
            else:
                rows[attempt.launch_attempt][source].append(row)
    # A revision verdict counts through its bound revision and watch, which must name the same nonce and head.
    watch_by_id = {w.id: w for w in watches}
    for verdict in verdicts:
        attempt, reason = mapped(verdict.dispatch_nonce)
        watch = watch_by_id.get(verdict.watch_id)
        revision = revisions_by_id.get(verdict.revision_id)
        if attempt is not None and (watch is None or revision is None):
            attempt, reason = None, "attempt_unproven"
        elif attempt is not None and (revision.dispatch_nonce != verdict.dispatch_nonce
                                      or watch.dispatch_nonce != verdict.dispatch_nonce
                                      or watch.head_sha != verdict.head_sha):
            attempt, reason = None, "attempt_conflict"
        if attempt is None:
            _lose(out, period, "revision_review", item.id, _naive(verdict.created_at), _naive(verdict.ended_at), reason)
            if _review_time_at_cutoff(verdict, period) is not None:
                review_gaps.add(reason)
        else:
            rows[attempt.launch_attempt]["revision_review"].append((watch.pr_number, verdict))

    # Active: planning and building, from recorded times only. Each attempt's watched and reviewed heads, and their
    # check runs in one read for the whole item (#1656: not three reads per attempt).
    heads_of: dict[str, tuple[set, set]] = {}
    for attempt in attempts:
        mine = rows[attempt.launch_attempt]
        watched = {(w.pr_number, w.head_sha) for w in mine["check_watch"]}
        heads_of[attempt.launch_attempt] = watched, watched | {(r.pr_number, r.head_sha) for r in mine["head_review"]} | {
            (pr, v.head_sha) for pr, v in mine["revision_review"]}
    check_runs = await _check_runs(db, item, repository, {pair for _, pairs in heads_of.values() for pair in pairs})
    for attempt in attempts:
        mine = rows[attempt.launch_attempt]
        bound_reviews = [(r.pr_number, r) for r in mine["head_review"]] + mine["revision_review"]
        # V2 review (PR #1566): a rework is one PR head that a verifier asked to change: a withdrawn verdict is not one,
        # and two verdicts on the same head (its exact-head and its revision verdict, or a repeat) are one rework.
        attempt.changes_required = len({
            (pr, review.head_sha)
            for pr, review in bound_reviews
            if review.verdict == "changes_required" and getattr(review, "status", None) != "withdrawn"
            and attempt.window.start <= _naive(review.created_at) <= attempt.window.end})
        for pr, review in bound_reviews:
            at = _review_time_at_cutoff(review, period)
            if at is None:
                continue
            if attempt.window.start <= at <= attempt.window.end:
                attempt.reviews.append(CollectedReview(pr, review.head_sha, at, review.verdict, review.cause))
            else:
                review_gaps.add("outside_attempts")
        owners = ({r.owner_member_id for r in mine["approval_request"]}
                  | {r.owner_member_id for r in revisions if mapped(r.dispatch_nonce)[0] is attempt})
        attempt.owner_member_id = owners.pop() if len(owners) == 1 else None
        plans = [r for r in mine["approval_request"] if r.request_kind == "initial_plan"]
        if plans:
            _place(out, period, attempt, "active", "planning", "owner", attempt.dispatched_at,
                   _naive(plans[0].created_at))
        watched, head_pairs = heads_of[attempt.launch_attempt]
        heads = _head_times(check_runs, head_pairs)
        statuses = await _commit_status_runs(db, item, repository, head_pairs, period[1])
        for status in statuses:
            if status.started_at is not None:
                pair = status.pr_number, status.head_sha
                heads[pair] = min(heads.get(pair, status.started_at), status.started_at)
        approved = next((r for r in plans if r.status == "approved" and r.decided_at), None)
        starts = ([(_naive(approved.decided_at), None)] if approved else []) + [
            (_naive(r.created_at), r.head_sha) for r in mine["head_review"] + [v for _, v in mine["revision_review"]]
            if r.verdict == "changes_required"]
        for begun, rejected in starts:  # a verdict's successor is another commit
            following = [t for (_, sha), t in heads.items() if t > begun and sha != rejected]
            if following:
                _place(out, period, attempt, "active", "building", "owner", begun, min(following))
        # Process: required checks per check, and review per verifier (#1418)
        firsts = workflow_run_starts(run for run in check_runs if (run.pr_number, run.head_sha) in watched)
        for run in _required_runs(check_runs, watched):
            queued = required_check_start(run, firsts)
            ended = _naive(run.completed_at)
            if queued is None or ended is None:
                continue
            # Keep the app separate from the name, which can contain punctuation.
            app = f"[{run.app_slug}]" if run.app_slug else ""
            actor = f"{run.repository}{app}:{run.check_name}"
            _place_required_run(out, period, attempt, actor, queued, ended, (run.repository.lower(), run.check_run_id))
        for status in statuses:
            if (status.required is True and (status.pr_number, status.head_sha) in watched
                    and status.started_at is not None and status.completed_at is not None):
                _place_required_run(out, period, attempt, status_actor(status.repository, status.check_name),
                                    status.started_at, status.completed_at, status.key)
        await _place_reviews(db, out, period, item, attempt, mine["check_watch"], bound_reviews,
                             revisions, events, heads, {r.leader_member_id for r in mine["approval_request"]})

    # Waiting on someone, by who had to answer
    by_request = {r.id: r for r in requests}
    ends, outcomes = _ends(events), _outcomes(events, period[1])
    initial_plans = await _initial_plans(db, requests)
    all_reviews = [*reviews, *verdicts]  # both kinds of exact-head verdict, whatever attempt they belong to
    for start in (e for e in events if e.event_kind in {f"{f}_wait_started" for f in ITEM_WAITS}):
        family, at = start.event_kind.removesuffix("_wait_started"), _when(start)
        if family in ("decision", "hold"):
            request = by_request.get(start.request_id)
            attempt, reason = mapped(request.dispatch_nonce) if request else (None, "request_not_recorded")
        elif family in ("ceiling", "provider"):
            attempt, reason = by_key.get((start.context_snapshot or {}).get("launch_attempt")), "attempt_not_recorded"
        else:
            attempt = next((a for a in attempts if a.opened_at <= at < a.window.end), None)
            reason = "outside_attempts"
        if attempt is None:
            _lose(out, period, family, item.id, at, _end_of(start, family, ends), reason)
            continue
        values = start.after_values or {}
        end = _end_of(start, family, ends)
        if family == "provider":
            _place(out, period, attempt, "process", "provider_blocked", values.get("provider") or "unknown",
                   at, min(end or attempt.window.end, attempt.window.end))
        else:
            facts = None
            if family == "decision":
                op = (start.operation_id or "").replace("decision_wait_started", "decision_wait_ended", 1)
                facts = _wait_facts(by_request.get(start.request_id), values.get("request_kind"), outcomes.get(op),
                                    all_reviews, revisions_by_id, period[1], initial_plans)
            _place(out, period, attempt, "waiting", family, values.get("awaited_role") or "unknown", at, end, facts)
    await _factory_spans(db, item, attempts, events, as_of, ends=ends, repository=repository, rollbacks=rollbacks)
    if review_gaps:
        out.review_gaps[item.id] = review_gaps
    return attempts


async def _factory_spans(db, item: _ItemRow, attempts: list[CollectedAttempt], events, as_of: datetime, *,
                         ends: dict[str, datetime] | None = None, repository: str | None | object = _READ,
                         rollbacks: list | None = None) -> None:
    """#1497: each attempt's limit time and recorded factory-caused spans, from its recorded dispatch to its end.

    The limit time is the attempt's first recorded effort or ceiling wait start at or before ``as_of``, however short
    the wait. Provider blocks and paused waits come from their own wait events, placed as the stage collector places
    them (a provider or ceiling wait by its launch, the others by time), so evidence before the campaign start is
    kept. The item's owner-observation rows add their waiting stretch (to its recorded end, its pause or its
    deadline) and their paused stretch (to its resumption, or ``as_of`` while paused), and the poll rollbacks of the
    item's repository add their window (to their resolution, or ``as_of`` while open) (V1 review 6100372271).

    The collector passes the ``ends`` of these events, the item's ``repository`` and the team's ``rollbacks``; each one
    not given is read here (#1656)."""
    by_key = {a.launch_attempt: a for a in attempts}
    ends = _ends(events) if ends is None else ends

    def holder(event, family: str) -> CollectedAttempt | None:
        at = _when(event)
        named = by_key.get((event.context_snapshot or {}).get("launch_attempt"))
        if family == "provider":
            return named
        if family == "pause":
            return next((a for a in attempts if _naive(a.opened_at or a.dispatched_at) <= at <= a.window.end), None)
        # A limit notice belongs to the attempt whose dispatch it falls in; a ceiling must also name it, and an effort
        # notice at a retry boundary goes to the later dispatch (V1 review 6100440758).
        live = [a for a in attempts if _naive(a.dispatched_at) <= at <= a.window.end]
        if family == "ceiling":
            return named if any(named is a for a in live) else None
        return max(live, key=lambda a: _naive(a.dispatched_at), default=None)

    reached: dict[int, datetime] = {}
    own: dict[int, list[tuple[str, datetime, datetime]]] = defaultdict(list)
    waiting_ended, pause_ended = {}, {}
    for event in events:  # one pass (#1656)
        if event.event_kind == "observation_wait_ended":
            if (pause_id := (event.after_values or {}).get("wait_pause_id")) is not None:
                waiting_ended[pause_id] = min(waiting_ended.get(pause_id, _when(event)), _when(event))
            continue
        family = event.event_kind.removesuffix("_wait_started")
        if family not in ("effort", "ceiling", "provider", "pause") or family == event.event_kind:
            continue
        # a paused row's recorded end: its pause wait's end event (V1 review 6100498017)
        if family == "pause" and (pause_id := (event.after_values or {}).get("wait_pause_id")) is not None:
            if (end := _end_of(event, "pause", ends)) is not None:
                pause_ended[pause_id] = min(pause_ended.get(pause_id, end), end)
        at = _when(event)
        attempt = holder(event, family) if at <= as_of else None
        if attempt is None:
            continue
        if family in ("effort", "ceiling"):
            reached[id(attempt)] = min(reached.get(id(attempt), at), at)
        else:
            own[id(attempt)].append(("provider_blocked" if family == "provider" else "observation_paused", at,
                                     min(_end_of(event, family, ends) or as_of, as_of)))
    shared, waiting, paused = [], [], []
    for row in (await db.execute(_columns(GithubOwnerObservationPause).where(
            GithubOwnerObservationPause.work_item_id == item.id))).all():
        ends_at = [t for t in (waiting_ended.get(row.id), _naive(row.paused_at) if row.paused_at else None) if t]
        waiting_end = min(ends_at) if ends_at else _naive(row.deadline)  # unrecorded: it blocks to its deadline only
        waiting.append(("observation_waiting", _naive(row.created_at), min(waiting_end, as_of)))
        recorded = [t for t in (pause_ended.get(row.id), _naive(row.resumed_at) if row.resumed_at else None) if t]
        paused_end = min(recorded) if recorded else (as_of if row.status == "paused" else None)
        if row.paused_at and paused_end is not None:
            paused.append(("observation_paused", _naive(row.paused_at), min(paused_end, as_of)))
    if repository is _READ:
        repository = await _repository(db, item)
    if repository is not None:
        shared += [("poll_rolled_back", _naive(row.first_seen_at),
                    min(_naive(row.resolved_at), as_of) if row.resolved_at else as_of)
                   for row in (await _poll_rollbacks(db) if rollbacks is None else rollbacks)
                   if row.subject.lower() == f"repo:{repository}"]
    for attempt in attempts:
        low, high = _naive(attempt.dispatched_at), attempt.window.end
        attempt.limit_reached_at = reached.get(id(attempt))
        mine = [span for span in waiting if span[1] >= low]  # a wait opened in an earlier dispatch is that dispatch's
        mine += [span for span in paused if low <= span[1] <= high]  # a pause stays with the dispatch it began in
        attempt.factory_spans = [(source, max(start, low), min(end, high))
                                 for source, start, end in own[id(attempt)] + shared + mine
                                 if max(start, low) < min(end, high)]


async def _repository(db, item: _ItemRow) -> str | None:
    """The scope's repository as the check history records it; history outlives its scope, whose id can be reused."""
    scope = (await db.execute(select(TeamGithubScope.repo_owner, TeamGithubScope.repo_name)
                              .where(TeamGithubScope.id == item.scope_id))).first()
    return f"{scope.repo_owner}/{scope.repo_name}".lower() if scope is not None else None


async def _poll_rollbacks(db) -> list:
    """Every recorded poll rollback finding; each item keeps those of its own repository."""
    return (await db.execute(_columns(OperationsFinding).where(OperationsFinding.kind == "poll_rolled_back"))).all()


async def _check_runs(db, item: _ItemRow, repository: str | None, pairs: set[tuple[int, str]]) -> list:
    """The check runs of the (PR, SHA) pairs' heads in the scope's own repository, in one read for the item; the
    filters below take each attempt's pairs from them."""
    if not pairs or repository is None:
        return []
    return (await db.execute(_columns(GithubCheckRunHistory).where(
        GithubCheckRunHistory.scope_id == item.scope_id, GithubCheckRunHistory.repository == repository,
        GithubCheckRunHistory.head_sha.in_({sha for _, sha in pairs})))).all()


def _required_runs(runs: list, pairs: set[tuple[int, str]]) -> list:
    """The required check runs of the watched (PR, SHA) pairs. A skipped run never ran and is no check time (#1565
    audit C1), as in the snapshot's CI measures."""
    return [run for run in runs
            if run.required is True and (run.pr_number, run.head_sha) in pairs and run.conclusion != "skipped"]


async def _commit_status_runs(db, item: _ItemRow, repository: str | None,
                              pairs: set[tuple[int, str]], as_of: datetime) -> list[StatusRun]:
    if not pairs or repository is None:
        return []
    status = GithubCommitStatusHistory
    rows = (await db.execute(_columns(status).join(TeamGithubScope, TeamGithubScope.id == status.scope_id).where(
        status.scope_id == item.scope_id, status.repository == repository, status.observed_at <= as_of,
        status.observed_at >= TeamGithubScope.created_at, status.head_sha.in_({sha for _, sha in pairs}),
    ))).all()
    return status_runs((row for row in rows if (row.pr_number, row.head_sha) in pairs), as_of)


def _place_required_run(out, period, attempt: CollectedAttempt, actor: str, started: datetime, ended: datetime,
                        key: RequiredRunKey) -> None:
    before = len(attempt.intervals)
    _place(out, period, attempt, "process", "required_check", actor, started, ended)
    if (len(attempt.intervals) > before
            or started == ended and attempt.window.start <= started <= attempt.window.end):
        # Zero-length runs are evidenced at a point and add no interval to the stage engine.
        attempt.placed_required_runs.add(key)


def _workflow_run(run) -> tuple | None:
    """Identify an Actions run attempt on its watched head, using the workflow path for legacy rows."""
    if run.app_id != ACTIONS_APP_ID or run.app_slug != "github-actions":
        return None
    workflow = run.workflow_run_id if run.workflow_run_id is not None else run.workflow_path
    if not workflow:
        return None
    return run.scope_id, run.repository.lower(), run.pr_number, run.head_sha, workflow, run.run_attempt


def workflow_run_starts(runs) -> dict[tuple, datetime]:
    """First job queued for each Actions workflow attempt, including jobs the gate depends on."""
    firsts: dict[tuple, datetime] = {}
    for run in runs:
        key, at = _workflow_run(run), _naive(run.job_created_at or run.started_at)
        if key is not None and at is not None and run.conclusion != "skipped":
            firsts[key] = min(firsts.get(key, at), at)
    return firsts


def required_check_start(run, workflow_starts: dict[tuple, datetime]) -> datetime | None:
    """Use one completion clock for required jobs in CI and the attempt timeline."""
    actions = run.app_id == ACTIONS_APP_ID and run.app_slug == "github-actions"
    other_app = not actions and (run.app_id is not None or run.app_slug is not None)
    if other_app:
        return _naive(run.started_at)
    return workflow_starts.get(_workflow_run(run), _naive(run.job_created_at or run.started_at))


_OWNER_HANDOFF = re.compile(
    r"\ADraft PR ([0-9]{1,15}) \(item ([0-9]{1,15}), #([0-9]{1,15})\) targets \S+\. Exact head: ([0-9a-f]{40})\."
)
_LEADER_HANDOFF = re.compile(
    r"\AReview PR #([0-9]{1,15}) for #([0-9]{1,15}) at ([0-9a-f]{40})\. "
    r"Work item ([0-9]{1,15}) is revision ([0-9]{1,9})\."
)


def historical_review_handoff_filter():
    """Direct review handoffs can predate durable binding events."""
    return (
        MailMessage.kind == "message", MailMessage.thread_root_id.is_(None), MailMessage.sender_type == "member",
        or_(MailMessage.body_markdown.startswith("Draft PR "), MailMessage.body_markdown.startswith("Review PR #")),
    )


async def _historical_review_starts(db, item, attempt, verdicts, leaders):
    senders = (leaders | {attempt.owner_member_id}) - {None}
    if not senders or not verdicts:
        return []
    messages = (await db.execute(
        select(MailMessage.sender_member_id, MailMessage.recipient_member_id, MailMessage.subject, MailMessage.body_markdown,
               MailMessage.created_at).where(
            *historical_review_handoff_filter(), MailMessage.sender_member_id.in_(senders),
            MailMessage.recipient_member_id.in_({key[3] for key in verdicts}),
            MailMessage.created_at >= attempt.dispatched_at, MailMessage.created_at <= attempt.window.end,
        ))).all()
    starts = []
    for sender, recipient, subject, body, at in messages:
        if sender == attempt.owner_member_id and (match := _OWNER_HANDOFF.match(body)):
            pr, item_id, number, head = match.groups()
            prefix = f"#{pr} ready for review at "
            short_head = (subject or "").removeprefix(prefix)
            if not (subject or "").startswith(prefix) or not 7 <= len(short_head) <= 40 or not head.startswith(short_head):
                continue
            revision = None
        elif sender in leaders and (match := _LEADER_HANDOFF.match(body)):
            pr, number, head, item_id, revision = match.groups()
        else:
            continue
        if int(item_id) != item.id or int(number) != item.issue_number:
            continue
        keys = [key for key, ends in verdicts.items()
                if key[:2] == (int(pr), head) and key[3] == recipient
                and (revision is None or key[2] == int(revision)) and _naive(at) <= max(ends)]
        if len(keys) == 1:  # an owner handoff without a revision cannot disambiguate a reused head
            starts.append((keys[0], _naive(at)))
    return starts


async def _place_reviews(db, out, period, item, attempt, watches, reviews, revisions, events, observed_heads, leaders):
    """Reconcile start and verdict evidence on the same attempt, PR, head, revision and verifier."""
    watch_by_id = {watch.id: watch for watch in watches}
    starts: dict[tuple, datetime] = {}
    notice_starts: dict[tuple, datetime] = {}
    verdicts: dict[tuple, list[datetime]] = defaultdict(list)
    open_reviews: set[tuple] = set()

    def record_start(key, at):
        if at is not None and attempt.dispatched_at <= at <= period[1]:
            starts[key] = min(starts.get(key, at), at)

    for event in events:
        snapshot, evidence = event.context_snapshot or {}, event.after_values or {}
        if event.event_kind == "review_start" and snapshot.get("launch_attempt") == attempt.launch_attempt:
            record_start((snapshot.get("pr_number"), evidence.get("head_sha"),
                          evidence.get("active_scope_revision"), evidence.get("reviewer_member_id")), _when(event))

    # A revision submission requests review of its submitted head. Its watch supplies the exact PR identity.
    submissions = {(rev.dispatch_nonce, rev.revision, rev.submitted_head_sha): _naive(rev.submitted_at)
                   for rev in revisions if rev.phase == "implementation" and rev.submitted_head_sha}
    watch_contexts = {(watch.pr_number, watch.head_sha, watch.scope_revision): watch for watch in watches}
    for pr, review in reviews:
        watch = watch_by_id.get(getattr(review, "watch_id", None))
        revision = watch.scope_revision if watch else review.scope_revision or 0
        context = pr, review.head_sha, revision
        key = (*context, review.reviewer_member_id)
        verdicts[key].append(_naive(review.created_at))
        if context in watch_contexts:
            record_start(key, submissions.get((review.dispatch_nonce, revision, review.head_sha)))

    for key, at in await _historical_review_starts(db, item, attempt, verdicts, leaders):
        record_start(key, at)

    # Older bindings may only have their checks-passed notice. Validate the message's recorded delivery identity.
    if watch_by_id:
        notices = (await db.execute(
            select(GithubRequiredCheckRecipient.watch_id, GithubRequiredCheckRecipient.member_id,
                   MailMessage.created_at, MailMessage.recipient_member_id, MailMessage.delivery_key)
            .join(MailMessage, MailMessage.id == GithubRequiredCheckRecipient.message_id)
            .where(GithubRequiredCheckRecipient.watch_id.in_(watch_by_id)))).all()
        for watch_id, member, at, recipient, key in notices:
            watch = watch_by_id[watch_id]
            if (watch.completion_kind == "success" and member == recipient
                    and key == f"required-checks:{watch_id}:member:{member}"):
                at = _naive(at)
                if attempt.dispatched_at <= at <= period[1]:
                    notice_starts[(watch.pr_number, watch.head_sha, watch.scope_revision, member)] = at
    for watch in watches:
        if watch.reviewer_member_id is not None:
            open_reviews.add((watch.pr_number, watch.head_sha, watch.scope_revision, watch.reviewer_member_id))

    head_starts = dict(observed_heads)
    for key, at in (*starts.items(), *notice_starts.items()):
        pair = key[:2]
        head_starts[pair] = min(head_starts.get(pair, at), at)
    for key, ends in verdicts.items():
        pair, first_verdict = key[:2], min(ends)
        head_starts[pair] = min(head_starts.get(pair, first_verdict), first_verdict)
    for key in sorted(starts.keys() | notice_starts.keys() | verdicts.keys(), key=str):
        start = starts.get(key, notice_starts.get(key))
        ends = sorted(verdicts.get(key, ()))
        first = next((end for end in ends if start is not None and end >= start), None)
        if any(period[0] <= end <= period[1] and (start is None or end < start) for end in ends):
            out.review_timing_gaps.setdefault(item.id, set()).add("review_start_not_recorded")
        if start is not None and (first is not None or not ends and key in open_reviews):
            pr, head = key[:2]
            head_started = head_starts[pr, head]
            replaced_at = min((at for (other_pr, other_head), at in head_starts.items()
                               if other_pr == pr and other_head != head and head_started < at <= period[1]),
                              default=None)
            end = min(first, replaced_at) if first is not None and replaced_at is not None else first or replaced_at
            if key not in starts and (end is None or end > max(start, period[0])):
                out.review_timing_gaps.setdefault(item.id, set()).add("review_start_not_recorded")
            _place(out, period, attempt, "process", "review", f"member:{key[3]}", start, end)


def _head_times(runs: list, pairs: set[tuple[int, str]]) -> dict[tuple[int, str], datetime]:
    """Each observed (PR, SHA) pair's first check run in the scope's repository; another PR's run is not that head."""
    firsts: dict[tuple[int, str], datetime] = {}
    for run in runs:
        pair = (run.pr_number, run.head_sha)
        for at in (run.job_created_at, run.started_at):
            if pair in pairs and at is not None:
                firsts[pair] = min(firsts.get(pair, _naive(at)), _naive(at))
    return firsts
