"""Stuck states and silent background failures, found by the factory itself (#941).

Detectors open a finding when a condition lasts long enough, keep it while it lasts, and resolve it when it
clears. Each open finding appears through the API and in ``/health`` (as ``health: degraded`` with reason codes).
A finding with a team is also sent once to its Supervisor. A level of the host is sent once to the Supervisor of each
team. The finding and its notices share one transaction.

Detection never breaks the work it watches: every public method catches its own failure, logs it and returns.
Keep prompts, tokens and raw errors out of findings. Workspace findings include the path and the redacted first
diagnostic line. Never include file contents.
"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter, deque
from collections.abc import Collection, Mapping, Set
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import TYPE_CHECKING, NamedTuple
from uuid import UUID

import httpx
from sqlalchemy import DateTime, String, and_, bindparam, cast, func, literal, or_, select, text, update
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal, Base
from app.models.database import (
    AgentTeamPreset,
    AgentTeamSlot,
    FactoryAuditEvent,
    GithubApprovalRequest,
    GithubRequiredCheckWatch,
    GithubWorkItem,
    GithubWorkspace,
    MailMessage,
    MailTeamMember,
    OperationsFinding,
    SupervisorSession,
    TeamGithubScope,
)
from app.services.agent_status_service import agent_status_service
from app.services.github_rate_limit_service import github_rate_limit_service
from app.services.host_monitoring_storage import _utc_for_storage

if TYPE_CHECKING:
    from app.services.dependency_rules import BaseTarget
    from app.services.installation.engine import CheckResult

logger = logging.getLogger(__name__)

VERIFYING_AFTER_MERGE = "verifying_after_merge"
ITEM_SKIPPED = "item_skipped"
PLAN_UNACKNOWLEDGED = "plan_unacknowledged"
ADMISSION_MISSING = "admission_missing"
POLL_ROLLED_BACK = "poll_rolled_back"
TEAM_SUMMARY_OVERLOAD = "team_summary_overload"
CAMPAIGN_FINISH_POLL_FAILED = "campaign_finish_poll_failed"
ASSIGNED_MEMBER_CANNOT_WAKE = "assigned_member_cannot_wake"
DEPENDENCY_BASE_MISMATCH = "dependency_base_mismatch"
DEPENDENCY_LINKS_UNREADABLE = "dependency_links_unreadable"
DISPATCH_ROUND_OVERDUE = "dispatch_round_overdue"
HOST_CRITICAL = "host_critical"
HOST_WARNING = "host_warning"
INSTALLATION_CHECK_FAILED = "installation_check_failed"
INSTALLATION_CHECKS_UNKNOWN = "installation_checks_unknown"
READY_LIST_UNREADABLE = "ready_list_unreadable"
RECOVERY_MERGE_PARENT_MISMATCH = "recovery_merge_parent_mismatch"
REPOSITORY_RENAMED = "repository_renamed"
SUPERVISOR_NOTICE_UNCOVERED = "supervisor_notice_uncovered"
TWO_SUPERVISORS = "two_supervisors"
WORKSPACE_PROVISION_FAILED = "workspace_provision_failed"
KINDS = (ADMISSION_MISSING, ASSIGNED_MEMBER_CANNOT_WAKE, CAMPAIGN_FINISH_POLL_FAILED, DEPENDENCY_BASE_MISMATCH,
         DEPENDENCY_LINKS_UNREADABLE, DISPATCH_ROUND_OVERDUE, HOST_CRITICAL, HOST_WARNING, INSTALLATION_CHECK_FAILED, ITEM_SKIPPED,
         PLAN_UNACKNOWLEDGED, POLL_ROLLED_BACK, READY_LIST_UNREADABLE, RECOVERY_MERGE_PARENT_MISMATCH, REPOSITORY_RENAMED, SUPERVISOR_NOTICE_UNCOVERED,
         TEAM_SUMMARY_OVERLOAD, TWO_SUPERVISORS, VERIFYING_AFTER_MERGE, WORKSPACE_PROVISION_FAILED)

# Fixed thresholds. They are code constants, not settings: a finding that depends on an operator remembering to
# tune it is another silent failure.
VERIFYING_AFTER_MERGE_MINUTES = 15  # an item still 'verifying' this long after GitHub reports its PR merged
SKIPPED_POLLS = 5                   # verification skipped the same item this many polls in a row
MISSING_ADMISSION_POLLS = 3         # a labeled ready issue had no work item for this many polls in a row
UNREAD_LINK_POLLS = 5               # a scope had unreadable issue links this many polls in a row
READY_LIST_POLLS = 3                # a scope's list of ready issues could not be read this many polls in a row
BASE_MISSES = 3                     # the workspaces of an item lacked the same merges this many times in a row
BASE_RETRY_SECONDS = 600            # from then on, the time between two tries
PLAN_ACK_MINUTES = 10               # an approved plan with no acknowledgement after this long is a stall (#2776)
SWEEP_LIMIT = 8                     # PR reads per poll for the merged check
NOTICE_SUBJECT = "Operations finding"
_HOST_ENDED = "The level has ended."
_HOST_KINDS = {"warning": HOST_WARNING, "critical": HOST_CRITICAL}
_NAME_TAKEN = "another repository has also had that name"
_SUMMARY_WINDOW = 300
_SUMMARY_FAILURE_THRESHOLD = 10
_SUMMARY_RECOVERY = 600
_SUMMARY_SWEEP_INTERVAL = 15
HEALTH_READ_SECONDS = 1.0
_SUMMARY_ENDPOINTS = {
    "team": "team summary",
    "filtered": "repository/harness summary",
    "work_item": "work-item summary",
}
_SUMMARY_FAILURE_PHASES = {"native", "dispatch", "pauses", "human_actions", "progress"}


# #2408: one statement for SQLite and PostgreSQL. Its conflict target names the open-row predicate of
# uix_operations_findings_open, so a resolved row stays history and a later gap opens a new episode on both.
_RECORD_UNCOVERED_NOTICE = text("""
    INSERT INTO operations_findings (kind, subject, detail, status, occurrences, first_seen_at, last_seen_at)
    SELECT :kind, :subject, :detail, 'open', 1, :now, :now
    WHERE EXISTS (SELECT 1 FROM agent_team_presets WHERE id = :preset_id AND supervisor_actor_id IS NULL)
    ON CONFLICT (kind, subject) WHERE status = 'open'
    DO UPDATE SET last_seen_at = :now, occurrences = operations_findings.occurrences + 1
    RETURNING id
""").bindparams(bindparam("now", type_=DateTime()))


async def record_uncovered_notice(db: AsyncSession, preset_id: int, notice_kind: str) -> bool:
    """Stage a missed notice in the caller's transaction, without sending Mail."""
    return (await db.scalar(_RECORD_UNCOVERED_NOTICE, {
        "kind": SUPERVISOR_NOTICE_UNCOVERED, "subject": f"team:{preset_id}:{notice_kind}",
        "detail": f"Team {preset_id} has no Supervisor for the {notice_kind} notice.",
        "now": datetime.utcnow(), "preset_id": preset_id,
    })) is not None


async def resolve_uncovered_notices(db: AsyncSession, preset_id: int, *, now: datetime | None = None) -> None:
    """Keep the team's missed notices as history in the caller's check-in or deletion transaction."""
    await db.execute(update(OperationsFinding).where(
        OperationsFinding.kind == SUPERVISOR_NOTICE_UNCOVERED,
        OperationsFinding.status == "open",
        OperationsFinding.subject.startswith(f"team:{preset_id}:"),
    ).values(status="resolved", resolved_at=now or datetime.utcnow()).execution_options(synchronize_session=False))


async def unacknowledged_plans(db: AsyncSession, *conditions):
    """Items whose approved initial plan the builder has not acknowledged in time (#2599). Read only.

    The approval must be for the current attempt, round and owner. Rows: id, scope_id, issue_number,
    member_id and builder.
    """
    return (await db.execute(
        select(GithubWorkItem.id, GithubWorkItem.scope_id, GithubWorkItem.issue_number,
               MailTeamMember.id.label("member_id"), MailTeamMember.display_name.label("builder"))
        .join(GithubApprovalRequest, and_(
            GithubApprovalRequest.work_item_id == GithubWorkItem.id,
            GithubApprovalRequest.dispatch_nonce == GithubWorkItem.dispatch_nonce,
            GithubApprovalRequest.approval_round == GithubWorkItem.approval_round_count,
        ))
        .join(MailTeamMember, and_(
            MailTeamMember.id == GithubApprovalRequest.owner_member_id,
            MailTeamMember.team_slot_id == GithubWorkItem.owner_slot_id,
        ))
        .where(
            GithubApprovalRequest.request_kind == "initial_plan",
            GithubApprovalRequest.status == "approved",
            GithubApprovalRequest.decided_at <= datetime.utcnow() - timedelta(minutes=PLAN_ACK_MINUTES),
            GithubWorkItem.dispatch_status == "dispatched",
            GithubWorkItem.ack_received_at.is_(None),
            GithubWorkItem.pr_number.is_(None),
            GithubWorkItem.milestone_replaced_at.is_(None),
            *conditions,
        )
        .order_by(GithubWorkItem.id)
    )).all()


def is_redirect(error: Exception) -> bool:
    """GitHub redirects the name of a repository only when it has another one."""
    return isinstance(error, httpx.HTTPStatusError) and error.response.is_redirect


def _visible_finding():
    from app.services.installation.runner import installation_runner

    return True if installation_runner.contributes_health() else OperationsFinding.kind != INSTALLATION_CHECK_FAILED


class HostStart(NamedTuple):
    """One start of a level of the host. Members can see all of it, so it has nothing about the source."""

    start_id: UUID  # random, and the same for as long as the level lasts
    level: str
    started_at: datetime


@dataclass(frozen=True)
class _BaseMiss:
    """The merges that the last workspace of an item lacked."""

    scope_id: int
    target: BaseTarget
    missing: frozenset[str]
    times: int  # in a row, for the same target and merges
    at: float

    def still_needed(self, target: BaseTarget, required: Collection[str]) -> bool:
        return self.target == target and self.missing.issubset(required)


class _SummaryFailureWindow:
    def __init__(self) -> None:
        # Per-second buckets bound memory even when a large burst of callers is refused.
        self.buckets: deque[tuple[int, Counter[tuple[str, str]]]] = deque()
        self.counts: Counter[tuple[str, str]] = Counter()
        self.latest_error = ""
        self.recovery_at: int | None = None
        self.overload_detail: str | None = None

    def prune(self, now: float) -> None:
        while self.buckets and self.buckets[0][0] <= now - _SUMMARY_WINDOW:
            _, expired = self.buckets.popleft()
            self.counts.subtract(expired)
        self.counts = +self.counts

    def add(self, now: float, preset_id: int, endpoint: str, kind: str, phase: str | None) -> None:
        self.prune(now)
        tick = int(now)
        if not self.buckets or self.buckets[-1][0] != tick:
            self.buckets.append((tick, Counter()))
        self.buckets[-1][1][endpoint, kind] += 1
        self.counts[endpoint, kind] += 1
        self.latest_error = "observation deadline exceeded" if kind == "timeout" else "observation busy"
        if phase in _SUMMARY_FAILURE_PHASES:
            self.latest_error += f" ({phase})"
        if self.counts.total() >= _SUMMARY_FAILURE_THRESHOLD:
            self.overload_detail = self.detail(preset_id)
            count = 0
            for observed, bucket in reversed(self.buckets):
                count += bucket.total()
                if count >= _SUMMARY_FAILURE_THRESHOLD:
                    self.recovery_at = observed + _SUMMARY_WINDOW + _SUMMARY_RECOVERY
                    break

    def detail(self, preset_id: int) -> str:
        endpoints: Counter[str] = Counter()
        kinds: Counter[str] = Counter()
        for (endpoint, kind), count in self.counts.items():
            endpoints[endpoint] += count
            kinds[kind] += count
        busiest = ", ".join(f"{endpoint} ({count})" for endpoint, count in endpoints.most_common())
        return (f"Team {preset_id} had {kinds['timeout']} timeouts and {kinds['busy']} busy refusals in five minutes. "
                f"Busiest /agent-teams summary reads: {busiest}. Latest error: {self.latest_error}.")


class OperationsHealthService:
    def __init__(self) -> None:
        # Consecutive-poll counters live in this process: a restart starts counting again, which can only delay a
        # finding, never invent one.
        self._skips: dict[tuple[int, int], int] = {}      # (scope id, work item id) -> polls in a row
        self._missing: dict[tuple[int, int], int] = {}    # (scope id, issue number) -> polls in a row
        self._unread_links: dict[int, int] = {}           # scope id -> polls in a row
        self._ready_list: dict[int, int] = {}             # scope id -> failed readings in a row
        self._base_misses: dict[int, _BaseMiss] = {}      # work item id -> its last try
        self._base_clock = monotonic
        self._assigned_unwakeable_since: dict[int, dict[int, float]] = {}
        self._wake_clock = monotonic
        self._summary_windows: dict[int, _SummaryFailureWindow] = {}
        self._summary_clock = monotonic
        self._summary_sweep_after = 0.0
        self._summary_sweep = asyncio.Lock()
        self._health_task: asyncio.Task[dict] | None = None
        self._last_findings_reasons: tuple[str, ...] = ()
        self._host_unsent: dict[tuple[str, str], tuple[str, str]] = {}  # kind and subject -> level and time
        self._sweep_cursor: dict[int, int] = {}           # scope id -> last work item id the merged sweep read
        # Every write uses a session of its own, never the caller's: detection cannot discard the poll's pending
        # writes, and it cannot hold SQLite's single write lock against them. Tests replace this factory.
        self._session = AsyncSessionLocal

    # ---- the finding lifecycle -------------------------------------------------------------------------

    async def _open(
        self, db: AsyncSession, *, kind: str, subject: str, detail: str,
        scope_id: int | None = None, work_item_id: int | None = None,
    ) -> bool:
        """Open the finding, or refresh it while it stays open. Returns True when a new one was opened."""
        now = datetime.utcnow()
        existing = await db.scalar(select(OperationsFinding).where(
            OperationsFinding.kind == kind, OperationsFinding.subject == subject,
            OperationsFinding.status == "open"))
        if existing is not None:
            existing.last_seen_at = now
            existing.occurrences = existing.occurrences + 1
            existing.detail = detail
            await db.commit()
            return False
        try:
            await self._stage_finding(db, kind=kind, subject=subject, detail=detail, now=now,
                                      scope_id=scope_id, work_item_id=work_item_id)
            await db.commit()  # the finding and its notice persist together or not at all
        except BaseException:
            await db.rollback()
            raise
        return True

    async def _stage_finding(
        self, db: AsyncSession, *, kind: str, subject: str, detail: str, now: datetime,
        scope_id: int | None, work_item_id: int | None = None,
    ) -> None:
        finding = OperationsFinding(
            kind=kind, subject=subject, detail=detail, scope_id=scope_id, work_item_id=work_item_id,
            first_seen_at=now, last_seen_at=now,
        )
        db.add(finding)
        await db.flush()
        await self._add_operator_notice(db, finding, scope_id, now)

    async def stage_supervisor_overlap(self, db: AsyncSession, *, actor_id: int, now: datetime) -> None:
        """Record once per running session in the actor-locked check-in transaction."""
        session = (await db.execute(select(SupervisorSession.id, SupervisorSession.scope_id).where(
            SupervisorSession.actor_id == actor_id, SupervisorSession.state == "running",
            SupervisorSession.ended_at.is_(None),
        ))).one_or_none()
        if session is None:
            return
        subject = f"supervisor_session:{session.id}"
        recorded = await db.scalar(select(OperationsFinding.id).where(
            OperationsFinding.kind == TWO_SUPERVISORS, OperationsFinding.subject == subject,
        ).limit(1))
        if recorded is None:
            await self._stage_finding(
                db, kind=TWO_SUPERVISORS, subject=subject, scope_id=session.scope_id, now=now,
                detail="A token check-in was received while the same Supervisor had a running managed session.",
            )

    async def record_supervisor_session_finding(
        self, db: AsyncSession, *, session_id: int, scope_id: int, code: str,
    ) -> None:
        detail = {
            "supervisor_stop_unproven": "Supervisor identity could not be verified during user removal.",
            "launch_incomplete_orphan_pane": "An incomplete Supervisor launch left a pane with unproven identity.",
        }[code]
        await self._open(db, kind=code, subject=f"supervisor_session:{session_id}",
                         detail=detail, scope_id=scope_id)

    async def resolve_supervisor_orphan_finding(self, db: AsyncSession, *, session_id: int, now: datetime) -> None:
        await db.execute(update(OperationsFinding).where(
            OperationsFinding.kind == "launch_incomplete_orphan_pane",
            OperationsFinding.subject == f"supervisor_session:{session_id}",
            OperationsFinding.status == "open",
        ).values(status="resolved", resolved_at=now).execution_options(synchronize_session=False))

    async def reconcile_recovery_merge_findings(
        self, db: AsyncSession, *, item_id: int | None = None, repository: tuple[str, str] | None = None,
    ) -> None:
        """Publish missing findings from the committed, exact-merge audit."""
        subject = literal("recovery_merge:") + cast(FactoryAuditEvent.id, String)
        recorded = select(OperationsFinding.id).where(
            OperationsFinding.kind == RECOVERY_MERGE_PARENT_MISMATCH,
            OperationsFinding.subject == subject,
        ).exists()
        pending = select(
            FactoryAuditEvent.id, FactoryAuditEvent.scope_id, FactoryAuditEvent.item_id, FactoryAuditEvent.after_values,
        ).where(
            FactoryAuditEvent.event_kind == "recovery_merge",
            FactoryAuditEvent.item_id.is_not(None),
            FactoryAuditEvent.after_values["parent_check"].as_string().in_(("mismatch", "unavailable")),
            ~recorded,
        )
        if item_id is not None:
            pending = pending.where(FactoryAuditEvent.item_id == item_id)
        if repository is not None:
            owner, repo = repository
            pending = pending.join(TeamGithubScope, TeamGithubScope.id == FactoryAuditEvent.scope_id).where(
                TeamGithubScope.repo_owner == owner, TeamGithubScope.repo_name == repo,
            )
        events = (await db.execute(pending.order_by(FactoryAuditEvent.id).limit(SWEEP_LIMIT))).all()
        for event in events:
            evidence = event.after_values
            merge_sha = evidence.get("merge_commit_sha") or "unavailable"
            await self._open(
                db, kind=RECOVERY_MERGE_PARENT_MISMATCH, subject=f"recovery_merge:{event.id}",
                scope_id=event.scope_id, work_item_id=event.item_id,
                detail=(f"Recovery merge parent check was {evidence['parent_check']} for work item "
                        f"{event.item_id}. Merge commit: {merge_sha}. Expected second parent: {evidence['head_sha']}."),
            )

    async def _add_operator_notice(
        self, db: AsyncSession, finding: OperationsFinding, scope_id: int | None, now: datetime,
    ) -> None:
        """Add (never commit) the Supervisor's notice: a system row, no member receipts, one per finding.

        A level of the host has one for each team.
        """
        if finding.kind in _HOST_KINDS.values():
            await self._add_host_notices(db, finding, now)
            return
        preset_id = await self._preset_id(db, finding, scope_id)
        if preset_id is None:
            return
        preset = await db.get(AgentTeamPreset, preset_id)
        if preset is None:
            return
        if preset.supervisor_actor_id is None:
            await record_uncovered_notice(db, preset.id, "operations_finding")
            return
        db.add(self._notice(finding, preset.id, preset.supervisor_actor_id, f"operations-finding:{finding.id}"))
        finding.notified_at = now

    async def _add_host_notices(self, db: AsyncSession, finding: OperationsFinding, now: datetime) -> None:
        """One for each team with a Supervisor. A team without one has the finding on the Overview."""
        teams = {f"{finding.kind}:{finding.subject}:team:{preset_id}": (preset_id, actor_id)
                 for preset_id, actor_id in await db.execute(
                     select(AgentTeamPreset.id, AgentTeamPreset.supervisor_actor_id)
                     .where(AgentTeamPreset.supervisor_actor_id.is_not(None)).order_by(AgentTeamPreset.id))}
        # A finding that opens again for the same start of a level is not told again.
        sent = set(await db.scalars(select(MailMessage.delivery_key).where(MailMessage.delivery_key.in_(teams))))
        for key, (preset_id, actor_id) in teams.items():
            if key not in sent:
                db.add(self._notice(finding, preset_id, actor_id, key))
                finding.notified_at = now

    def _notice(self, finding: OperationsFinding, preset_id: int, actor_id: int, delivery_key: str) -> MailMessage:
        lasts = "" if finding.detail.endswith(_HOST_ENDED) else (
            "The finding stays open and shows in /health until the condition clears. ")
        return MailMessage(
            kind="message",
            sender_type="system",
            audience_type="team_preset",
            audience_id=str(preset_id),
            subject=NOTICE_SUBJECT,
            body_markdown=(
                f"{finding.detail} Reason code: {finding.kind}. {lasts}This notice grants no authority."
            ),
            payload={
                "notice": "operations_finding", "finding_id": finding.id, "kind": finding.kind,
                "subject": finding.subject, "detail": finding.detail,
                "supervisor_actor_id": actor_id,
            },
            delivery_key=delivery_key,
        )

    @staticmethod
    async def _preset_id(db: AsyncSession, finding: OperationsFinding, scope_id: int | None) -> int | None:
        if scope_id is not None:
            return await db.scalar(select(TeamGithubScope.preset_id).where(TeamGithubScope.id == scope_id))
        if finding.kind == TEAM_SUMMARY_OVERLOAD:
            return int(finding.subject.removeprefix("team:"))
        if finding.kind in (POLL_ROLLED_BACK, DISPATCH_ROUND_OVERDUE) and finding.subject.startswith("repo:"):
            owner, _, repo = finding.subject.removeprefix("repo:").partition("/")
            return await db.scalar(
                select(TeamGithubScope.preset_id).where(
                    TeamGithubScope.repo_owner == owner, TeamGithubScope.repo_name == repo,
                ).order_by(TeamGithubScope.id).limit(1))
        return None

    async def _resolve(self, db: AsyncSession, findings: list[OperationsFinding]) -> None:
        if not findings:
            return
        now = datetime.utcnow()
        await db.execute(update(OperationsFinding).where(
            OperationsFinding.id.in_([finding.id for finding in findings]),
            OperationsFinding.status == "open",
        ).values(status="resolved", resolved_at=now).execution_options(synchronize_session=False))
        await db.commit()

    async def _open_findings(
        self, db: AsyncSession, kind: str, *, scope_id: int | None = None, subject: str | None = None,
    ) -> list[OperationsFinding]:
        query = select(OperationsFinding).where(OperationsFinding.kind == kind, OperationsFinding.status == "open")
        if scope_id is not None:
            query = query.where(OperationsFinding.scope_id == scope_id)
        if subject is not None:
            query = query.where(OperationsFinding.subject == subject)
        return list((await db.scalars(query.execution_options(populate_existing=True))).all())

    # ---- detector 1: still verifying after the PR merged -------------------------------------------------

    async def sweep_verifying_after_merge(self, scope_id: int, owner: str, repo: str, client) -> None:
        """An item still verifying when GitHub's own merged_at is at least 15 minutes old."""
        try:
            async with self._session() as db:
                now = datetime.utcnow()
                candidates = (await db.execute(
                    select(GithubWorkItem.id, GithubWorkItem.pr_number).where(
                        GithubWorkItem.scope_id == scope_id, GithubWorkItem.dispatch_status == "verifying",
                        GithubWorkItem.pr_number.is_not(None),
                    ).order_by(GithubWorkItem.id))).all()
                # Read at most SWEEP_LIMIT PRs a poll and rotate from where the last poll stopped, so a first group
                # of unmerged PRs cannot starve the rest.
                cursor = self._sweep_cursor.get(scope_id, 0)
                after = [row for row in candidates if row.id > cursor]
                batch = (after + [row for row in candidates if row.id <= cursor])[:SWEEP_LIMIT]
                self._sweep_cursor[scope_id] = batch[-1].id if batch else 0
                for item_id, pr_number in batch:
                    try:
                        pull = await client.get_pull(owner, repo, pr_number)
                    except Exception:
                        continue  # an unreadable PR is not a finding
                    merged_at = self._merged_at(pull)
                    if merged_at is None or now - merged_at < timedelta(minutes=VERIFYING_AFTER_MERGE_MINUTES):
                        continue
                    await self._open(
                        db, kind=VERIFYING_AFTER_MERGE, subject=f"work_item:{item_id}", scope_id=scope_id,
                        work_item_id=item_id,
                        detail=(f"Work item {item_id} (PR #{pr_number}) is still verifying "
                                f"{VERIFYING_AFTER_MERGE_MINUTES} or more minutes after GitHub reports the PR merged."))
                # A finding closes when its item is no longer verifying.
                for finding in await self._open_findings(db, VERIFYING_AFTER_MERGE, scope_id=scope_id):
                    status = await db.scalar(select(GithubWorkItem.dispatch_status).where(
                        GithubWorkItem.id == finding.work_item_id))
                    if status != "verifying":
                        await self._resolve(db, [finding])
        except Exception:
            self._failed("verifying_after_merge sweep")

    @staticmethod
    def _merged_at(pull) -> datetime | None:
        """GitHub's own merge time as naive UTC, or None when the PR is not merged or the time is unreadable."""
        if not isinstance(pull, dict) or pull.get("merged") is not True:
            return None
        raw = pull.get("merged_at")
        if not isinstance(raw, str):
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.replace(tzinfo=None) if parsed.tzinfo is None else parsed.astimezone(
            timezone.utc).replace(tzinfo=None)

    # ---- detector 2: skipped by verification, poll after poll ------------------------------------------

    async def record_verification_skips(self, scope_id: int, skipped: set[int]) -> None:
        """Called after the poll's commit with the items verification skipped in this poll."""
        try:
            async with self._session() as db:
                for item_id in sorted(skipped):
                    key = (scope_id, item_id)
                    self._skips[key] = self._skips.get(key, 0) + 1
                    if self._skips[key] >= SKIPPED_POLLS:
                        await self._open(
                            db, kind=ITEM_SKIPPED, subject=f"work_item:{item_id}", scope_id=scope_id,
                            work_item_id=item_id,
                            detail=(f"Verification skipped work item {item_id} on "
                                    f"{self._skips[key]} polls in a row."))
                # Only this scope's counters: another scope's poll is a different run.
                for key in [key for key in self._skips if key[0] == scope_id and key[1] not in skipped]:
                    del self._skips[key]
                for finding in await self._open_findings(db, ITEM_SKIPPED, scope_id=scope_id):
                    if finding.work_item_id not in skipped:
                        await self._resolve(db, [finding])
        except Exception:
            self._failed("verification skip record")

    # ---- detector 3: a ready issue with no work item ---------------------------------------------------

    async def record_admissions(self, scope_id: int, labeled_numbers: set[int]) -> None:
        """Called right after the poll committed its admissions, with the issue numbers GitHub listed."""
        try:
            async with self._session() as db:
                present = set((await db.scalars(select(GithubWorkItem.issue_number).where(
                    GithubWorkItem.scope_id == scope_id, GithubWorkItem.issue_number.in_(labeled_numbers)))).all()
                ) if labeled_numbers else set()
                missing = labeled_numbers - present
                for number in sorted(missing):
                    key = (scope_id, number)
                    self._missing[key] = self._missing.get(key, 0) + 1
                    if self._missing[key] >= MISSING_ADMISSION_POLLS:
                        await self._open(
                            db, kind=ADMISSION_MISSING, subject=f"scope:{scope_id}:issue:{number}", scope_id=scope_id,
                            detail=(f"Issue #{number} carries the dispatch label but has had no work item for "
                                    f"{self._missing[key]} polls in a row."))
                for key in [key for key in self._missing if key[0] == scope_id and key[1] not in missing]:
                    del self._missing[key]
                for finding in await self._open_findings(db, ADMISSION_MISSING, scope_id=scope_id):
                    if int(finding.subject.rsplit(":", 1)[1]) not in missing:
                        await self._resolve(db, [finding])
        except Exception:
            self._failed("admission record")

    # ---- detector: a ready list that stays unreadable ---------------------------------------------------

    async def record_ready_list(self, scope_id: int, error: Exception | None) -> None:
        """Called once in each poll. The third failure in a row opens the finding, a full list closes it."""
        reason = "GitHub redirects its name, so the repository has another name" if error and is_redirect(error) \
            else type(error).__name__
        failures = self._ready_list[scope_id] = self._ready_list.get(scope_id, 0) + 1 if error else 0
        subject = f"scope:{scope_id}"
        try:
            async with self._session() as db:
                if not error:
                    await self._resolve(db, await self._open_findings(db, READY_LIST_UNREADABLE, subject=subject))
                elif failures >= READY_LIST_POLLS:
                    await self._open(
                        db, kind=READY_LIST_UNREADABLE, subject=subject, scope_id=scope_id,
                        detail=(f"The list of ready issues of scope {scope_id} could not be read for {failures} polls "
                                f"in a row ({reason}). No new work starts there. Work under way goes on."))
        except Exception:
            self._failed("ready list record")

    # ---- detector: links that stay unreadable ----------------------------------------------------------

    async def record_unread_links(self, scope_id: int, unread: Set[int], paused_until: datetime | None) -> None:
        """Called once in each poll that evaluates the scope, with the waiting issues whose links it could not read.

        It opens the finding in the fifth poll in a row, and closes it in the first poll that reads all.
        """
        if unread:
            self._unread_links[scope_id] = self._unread_links.get(scope_id, 0) + 1
        else:
            self._unread_links.pop(scope_id, None)
        subject = f"scope:{scope_id}"
        try:
            async with self._session() as db:
                findings = await self._open_findings(db, DEPENDENCY_LINKS_UNREADABLE, subject=subject)
                if not unread:
                    await self._resolve(db, findings)
                elif findings or self._unread_links[scope_id] >= UNREAD_LINK_POLLS:
                    named = ", ".join(f"#{number}" for number in sorted(unread)[:10])
                    more = f" and {len(unread) - 10} more" if len(unread) > 10 else ""
                    pause = (f" GitHub's GraphQL limit stops the reading until {paused_until:%Y-%m-%d %H:%M} UTC."
                             if paused_until else "")
                    await self._open(
                        db, kind=DEPENDENCY_LINKS_UNREADABLE, subject=subject, scope_id=scope_id,
                        detail=(f"The \"blocked by\" links of waiting issues in scope {scope_id} could not be read for "
                                f"at least {UNREAD_LINK_POLLS} polls in a row: {named}{more}.{pause}"))
        except Exception:
            self._failed("unread links record")

    async def record_base_check(
        self, scope_id: int, item: GithubWorkItem, target: BaseTarget, missing: Collection[str], prepared: str,
    ) -> None:
        """Called after each check of a workspace. The third equal failure in a row opens the finding."""
        item_id, last, times = item.id, self._base_misses.pop(item.id, None), 1
        if missing:
            if last and (last.target, last.missing) == (target, frozenset(missing)):
                times += last.times
            self._base_misses[item_id] = _BaseMiss(scope_id, target, frozenset(missing), times, self._base_clock())
        subject = f"work_item:{item_id}"
        try:
            async with self._session() as db:
                if not missing:
                    await self._resolve(db, await self._open_findings(db, DEPENDENCY_BASE_MISMATCH, subject=subject))
                elif times >= BASE_MISSES:
                    await self._open(
                        db, kind=DEPENDENCY_BASE_MISMATCH, subject=subject, scope_id=scope_id, work_item_id=item_id,
                        detail=(f"Issue #{item.issue_number} could not start {times} times in a row. The base branch is "
                                f"{target.branch}. Its workspace was made from {prepared} and does not prove these "
                                f"merges: {', '.join(sorted(missing))}."))
        except Exception:
            self._failed("base check record")

    def missing_from_base(self, item_id: int, target: BaseTarget, required: Collection[str]) -> frozenset[str]:
        """The merges that keep the item from another try now. Another target or requirement is tried at once."""
        last = self._base_misses.get(item_id)
        if (last is None or last.times < BASE_MISSES or not last.still_needed(target, required)
                or self._base_clock() - last.at >= BASE_RETRY_SECONDS):
            return frozenset()
        return last.missing

    async def settle_base_checks(
        self, scope_id: int, needs: Mapping[int, tuple[BaseTarget, Collection[str]] | None],
    ) -> None:
        """Called in each poll with what each waiting item needs now. ``None``: the poll does not know it.

        It forgets the failures of an item that needs something else or waits no more, and closes their findings.
        After a restart the failures are not known: the finding then stays while the item needs any merge.
        """
        known = dict(self._base_misses)

        def is_over(item_id: int) -> bool:
            if item_id not in needs or needs[item_id] is None:
                return item_id not in needs
            target, required = needs[item_id]
            return not (known[item_id].still_needed(target, required) if item_id in known else required)

        for item_id in [item_id for item_id, last in known.items() if last.scope_id == scope_id and is_over(item_id)]:
            del self._base_misses[item_id]
        try:
            async with self._session() as db:
                await self._resolve(db, [
                    finding for finding in await self._open_findings(db, DEPENDENCY_BASE_MISMATCH, scope_id=scope_id)
                    if is_over(finding.work_item_id)])
        except Exception:
            self._failed("base check settlement")

    async def record_unacknowledged_plans(self, scope_id: int) -> None:
        """Report the approved plans that no builder acknowledged. It sends no wake and changes no item."""
        try:
            async with self._session() as db:
                current = set()
                for row in await unacknowledged_plans(db, GithubWorkItem.scope_id == scope_id):
                    subject = f"work_item:{row.id}"
                    current.add(subject)
                    await self._open(
                        db, kind=PLAN_UNACKNOWLEDGED, scope_id=scope_id, work_item_id=row.id, subject=subject,
                        detail=(f"The plan for issue #{row.issue_number} (work item {row.id}) was approved more than "
                                f"{PLAN_ACK_MINUTES} minutes ago. The builder {row.builder} (member {row.member_id}) "
                                "has not acknowledged it."),
                    )
                findings = await self._open_findings(db, PLAN_UNACKNOWLEDGED, scope_id=scope_id)
                await self._resolve(db, [finding for finding in findings if finding.subject not in current])
        except Exception:
            self._failed("unacknowledged plan observation")

    async def record_assigned_mail_wakes(self, scope_id: int, interval_seconds: int) -> None:
        """Observe assigned owners and current reviewers without sending a wake."""
        from app.services.github_verification_service import _latest_member

        try:
            async with self._session() as db:
                preset_id = await db.scalar(select(TeamGithubScope.preset_id).where(TeamGithubScope.id == scope_id))
                if preset_id is None:
                    self._assigned_unwakeable_since.pop(scope_id, None)
                    return

                active_items = (
                    GithubWorkItem.scope_id == scope_id,
                    GithubWorkItem.milestone_replaced_at.is_(None),
                    GithubWorkItem.dispatch_status.in_(
                        ("dispatched", "verifying", "ready_for_review", "awaiting_human_review")),
                )
                owners = select(GithubWorkItem.owner_slot_id).where(*active_items)
                reviewers = select(GithubRequiredCheckWatch.reviewer_member_id).join(
                    GithubWorkItem, and_(
                        GithubWorkItem.id == GithubRequiredCheckWatch.work_item_id,
                        GithubWorkItem.dispatch_nonce == GithubRequiredCheckWatch.dispatch_nonce,
                        GithubWorkItem.active_scope_revision == GithubRequiredCheckWatch.scope_revision,
                        GithubWorkItem.pr_number == GithubRequiredCheckWatch.pr_number,
                        GithubWorkItem.owner_slot_id == GithubRequiredCheckWatch.owner_slot_id,
                        GithubWorkItem.verification_head_sha == GithubRequiredCheckWatch.head_sha,
                    ),
                ).where(*active_items)
                current_owner = and_(AgentTeamSlot.id.in_(owners), MailTeamMember.id == _latest_member(AgentTeamSlot.id))
                # Required-check delivery also treats duplicate reviewer identities on a slot as unknown.
                unique_slots = (select(MailTeamMember.team_slot_id)
                                .where(MailTeamMember.team_preset_id == preset_id)
                                .group_by(MailTeamMember.team_slot_id).having(func.count() == 1))
                resolved = or_(current_owner, MailTeamMember.team_slot_id.in_(unique_slots))
                assignments = (await db.execute(
                    select(MailTeamMember, resolved).join(AgentTeamSlot, AgentTeamSlot.id == MailTeamMember.team_slot_id)
                    .where(MailTeamMember.participant_kind == "team_slot", MailTeamMember.team_preset_id == preset_id,
                           AgentTeamSlot.preset_id == preset_id, AgentTeamSlot.enabled.is_(True),
                           or_(current_owner, MailTeamMember.id.in_(reviewers)))
                )).all()
                members = [member for member, is_resolved in assignments if is_resolved]
                # Wakeability uses the Mail projection; native activity is unnecessary for this finding.
                statuses = await agent_status_service.for_members(db, members, activities={})
                now = self._wake_clock()
                previous = self._assigned_unwakeable_since.get(scope_id, {})
                current: dict[int, float] = {}
                assigned = {f"scope:{scope_id}:member:{member.id}" for member, _ in assignments}
                healthy: set[str] = set()
                for member in members:
                    status = statuses.get(member.id)
                    if status is None:
                        continue
                    subject = f"scope:{scope_id}:member:{member.id}"
                    if status.wake_state == "can_wake":
                        healthy.add(subject)
                    if status.wake_state != "cannot_wake" or status.wake_reason == "observation_unavailable":
                        continue
                    since = previous.get(member.id, now)
                    current[member.id] = since
                    if now - since > interval_seconds:
                        await self._open(
                            db, kind=ASSIGNED_MEMBER_CANNOT_WAKE, scope_id=scope_id, subject=subject,
                            detail=(f"Agent Mail cannot wake assigned team member {member.id} "
                                    f"({status.wake_reason}) after more than one dispatch poll interval."),
                        )
                if current:
                    self._assigned_unwakeable_since[scope_id] = current
                else:
                    self._assigned_unwakeable_since.pop(scope_id, None)
                findings = await self._open_findings(db, ASSIGNED_MEMBER_CANNOT_WAKE, scope_id=scope_id)
                await self._resolve(db, [finding for finding in findings
                                         if finding.subject not in assigned or finding.subject in healthy])
        except Exception:
            self._assigned_unwakeable_since.pop(scope_id, None)
            self._failed("assigned Mail wake observation")

    async def record_workspace_health(self, scope_id: int, *, workspace_id: int | None = None) -> None:
        """Check committed provisioning results after a repository poll or a single workspace reprobe."""
        from app.services.dispatch_workspace_provisioning import _PENDING
        from app.services.github_workspace_service import _redact_git_diagnostic

        try:
            async with self._session() as db:
                query = select(GithubWorkspace.id, GithubWorkspace.path, GithubWorkspace.provision_error).where(
                    GithubWorkspace.scope_id == scope_id, GithubWorkspace.enabled.is_(False),
                    GithubWorkspace.provision_error.is_not(None), GithubWorkspace.provision_error != _PENDING,
                )
                target_subject = None
                if workspace_id is not None:
                    query = query.where(GithubWorkspace.id == workspace_id)
                    target_subject = f"workspace:{workspace_id}"
                findings = await self._open_findings(
                    db, WORKSPACE_PROVISION_FAILED, scope_id=scope_id, subject=target_subject,
                )
                failed = set()
                for row in (await db.execute(query)).all():
                    if not row.provision_error.strip():
                        continue
                    subject = f"workspace:{row.id}"
                    failed.add(subject)
                    first_line = _redact_git_diagnostic(row.provision_error.splitlines()[0])
                    await self._open(
                        db, kind=WORKSPACE_PROVISION_FAILED, subject=subject, scope_id=scope_id,
                        detail=f"Provisioning disabled workspace {row.path} in scope {scope_id}. {first_line}",
                    )
                await self._resolve(db, [finding for finding in findings if finding.subject not in failed])
        except Exception as error:
            logger.warning("Workspace health check failed (%s)", type(error).__name__)

    # ---- detector 4: a poll whose writes were rolled back -----------------------------------------------

    async def record_poll_failure(self, owner: str, repo: str, error: BaseException, stage: str | None = None) -> None:
        """A repo run raised, so its session was discarded with everything it had not committed."""
        where = f" in {stage}" if stage else ""
        try:
            async with self._session() as db:
                await self._open(
                    db, kind=POLL_ROLLED_BACK, subject=f"repo:{owner}/{repo}",
                    detail=(f"A poll of {owner}/{repo} failed{where} ({type(error).__name__}) and its uncommitted "
                            "writes were discarded."))
        except Exception:
            self._failed(f"poll failure record for {owner}/{repo}")

    async def record_poll_success(self, owner: str, repo: str) -> None:
        try:
            async with self._session() as db:
                await self._resolve(db, await self._open_findings(
                    db, POLL_ROLLED_BACK, subject=f"repo:{owner}/{repo}"))
                await self.reconcile_recovery_merge_findings(db, repository=(owner, repo))
                scope_ids = (await db.scalars(select(TeamGithubScope.id).where(
                    TeamGithubScope.repo_owner == owner, TeamGithubScope.repo_name == repo,
                ))).all()
            for scope_id in scope_ids:
                await self.record_workspace_health(scope_id)
        except Exception:
            self._failed("poll success record")

    # ---- detector: the rounds of a repository do not end --------------------------------------------------

    async def record_overdue_rounds(self, overdue: Mapping[str, str], unknown: Set[str]) -> None:
        """``overdue`` has a text for each repository. ``unknown``: without a finished round, an old finding stays."""
        try:
            async with self._session() as db:
                for repository, detail in overdue.items():
                    await self._open(db, kind=DISPATCH_ROUND_OVERDUE, subject=f"repo:{repository}", detail=detail)
                kept = {f"repo:{repository}" for repository in overdue.keys() | unknown}
                await self._resolve(db, [finding for finding in await self._open_findings(db, DISPATCH_ROUND_OVERDUE)
                                         if finding.subject not in kept])
        except Exception:
            self._failed("overdue dispatch rounds")

    # ---- detector: a watched repository has another name -------------------------------------------------

    async def record_repository_names(self, current: Mapping[str, str | None], conflicts: Set[str]) -> None:
        """``current`` has GitHub's present name for a name in lower case. None: the name has had two repositories.

        ``conflicts``: every name that has had two, also without an answer in this round.
        """
        try:
            async with self._session() as db:
                scopes = (await db.execute(select(
                    TeamGithubScope.id, TeamGithubScope.repo_owner, TeamGithubScope.repo_name))).all()
                kept = set()
                for scope_id, owner, repo in scopes:
                    watched = f"{owner}/{repo}"
                    subject = f"scope:{scope_id}:{watched.lower()}"
                    now_named = current.get(watched.lower(), "")
                    if now_named is not None and now_named.lower() == watched.lower():
                        continue
                    kept.add(subject)
                    if now_named == "":  # not asked in this round
                        # #2984: the finding of a conflict can fail after the conflict is stored, so make a missing
                        # one. An open finding keeps its text, and a resolved conflict finding stays resolved.
                        if watched.lower() not in conflicts or await db.scalar(select(OperationsFinding.id).where(
                                OperationsFinding.kind == REPOSITORY_RENAMED, OperationsFinding.subject == subject,
                                or_(OperationsFinding.status == "open",
                                    OperationsFinding.detail.contains(_NAME_TAKEN))).limit(1)):
                            continue
                        now_named = None
                    detail = (
                        f"Scope {scope_id} watches {watched}, and {_NAME_TAKEN}. Records under the name can belong "
                        "to either one, so a dependency on them waits. Make sure that the scope points to the right "
                        "repository. If it has work of the other one, remove the scope and add it again."
                        if now_named is None else
                        f"Scope {scope_id} watches {watched}, but the repository is now {now_named}. Change the name "
                        "in the settings of this repository. Waiting work stays. Work that has started or stopped must "
                        "end first.")
                    await self._open(db, kind=REPOSITORY_RENAMED, subject=subject, scope_id=scope_id, detail=detail)
                await self._resolve(db, [finding for finding in await self._open_findings(db, REPOSITORY_RENAMED)
                                         if finding.subject not in kept])
        except Exception:
            self._failed("repository names")

    async def record_campaign_finish_poll(self, failure: str | None) -> None:
        """Expose a failed finish tick through operations health until a clean tick succeeds."""
        kind = CAMPAIGN_FINISH_POLL_FAILED
        subject = "poller:campaign_finish"
        try:
            async with self._session() as db:
                if failure is None:
                    await self._resolve(db, await self._open_findings(db, kind, subject=subject))
                else:
                    await self._open(db, kind=kind, subject=subject, detail=failure)
        except Exception:  # noqa: BLE001  (diagnostics must leave the poller running)
            self._failed("campaign finish poll finding")

    async def record_host_levels(self, levels: Collection[HostStart]) -> None:
        """Keep one finding for each level of the host, and tell the Supervisor of each team once when it starts.

        ``levels`` is the complete list of present levels: a level that is not in it, or is ``normal``, has
        ended. A list with a wrong entry, such as an unknown level, is logged and changes nothing. A start that could
        not be stored is kept in memory, also after its end, until a later call can store it.
        """
        try:
            present = {}
            for start_id, level, started_at in levels:
                if level != "normal" and level not in _HOST_KINDS:
                    raise ValueError("a level of the host has an unknown name")
                subject, started = f"host:{UUID(str(start_id))}", f"{_utc_for_storage(started_at):%Y-%m-%d %H:%M} UTC"
                if level != "normal":
                    present[_HOST_KINDS[level], subject] = (level, started)
            self._host_unsent.update(present)  # only now: a wrong list must not change anything
            async with self._session() as db:
                for start, (level, started) in tuple(self._host_unsent.items()):
                    detail = f"The computer of the factory has a problem at the level {level} since {started}. "
                    detail += "An admin must look at it." if start in present else _HOST_ENDED
                    await self._open(db, kind=start[0], subject=start[1], detail=detail)
                    self._host_unsent.pop(start, None)
                await self._resolve(db, [finding for kind in _HOST_KINDS.values()
                                         for finding in await self._open_findings(db, kind)
                                         if (finding.kind, finding.subject) not in present])
        except Exception:
            self._failed("levels of the host")

    def note_team_summary_failure(self, preset_id: int, endpoint: str, kind: str, phase: str | None = None) -> None:
        """Record one failed observation or busy refusal without doing database work on the summary path."""
        now = self._summary_clock()
        window = self._summary_windows.setdefault(preset_id, _SummaryFailureWindow())
        was_overloaded = window.recovery_at is not None and now < window.recovery_at
        window.add(now, preset_id, _SUMMARY_ENDPOINTS[endpoint], kind, phase)
        if not was_overloaded and window.recovery_at is not None and now < window.recovery_at:
            self._summary_sweep_after = now

    async def _sweep_team_summary_failures(self) -> None:
        if self._summary_clock() < self._summary_sweep_after:
            return
        async with self._summary_sweep:
            now = self._summary_clock()
            if now < self._summary_sweep_after:
                return
            self._summary_sweep_after = now + _SUMMARY_SWEEP_INTERVAL
            try:
                async with self._session() as db:
                    findings = {row.subject: row for row in await self._open_findings(db, TEAM_SUMMARY_OVERLOAD)}
                    wall_now = datetime.now(timezone.utc).replace(tzinfo=None)
                    resolved = []
                    for preset_id, window in tuple(self._summary_windows.items()):
                        window.prune(now)
                        subject = f"team:{preset_id}"
                        finding = findings.pop(subject, None)
                        recovery_at = window.recovery_at
                        if recovery_at is not None and now < recovery_at:
                            self._summary_sweep_after = min(self._summary_sweep_after, recovery_at)
                            # Keep the last over-threshold detail visible during the recovery interval, even
                            # if the first health read came after the sample count dropped below threshold.
                            detail = window.overload_detail
                            still_overloaded = window.counts.total() >= _SUMMARY_FAILURE_THRESHOLD
                            if detail and (finding is None or finding.detail != detail or (
                                still_overloaded and wall_now - finding.last_seen_at >= timedelta(minutes=1)
                            )):
                                await self._open(db, kind=TEAM_SUMMARY_OVERLOAD, subject=subject, detail=detail)
                        elif recovery_at is not None:
                            if finding is not None:
                                resolved.append(finding)
                            elif not window.counts:
                                del self._summary_windows[preset_id]
                        elif finding is not None:
                            findings[subject] = finding
                        elif not window.counts:
                            del self._summary_windows[preset_id]
                    # After restart the samples are gone. Allow the last observed window to clear first.
                    resolved.extend(row for row in findings.values() if (
                        wall_now - row.last_seen_at >= timedelta(seconds=_SUMMARY_WINDOW + _SUMMARY_RECOVERY)
                    ))
                    await self._resolve(db, resolved)
            except OperationalError as error:
                if "no such table" not in str(error.orig).lower():
                    self._failed("team summary overload sweep")
            except Exception:
                self._failed("team summary overload sweep")

    async def record_installation_checks(self, results: list[CheckResult], *, enabled: bool) -> None:
        """Reconcile known installation outcomes without a scope or notice."""
        try:
            async with self._session() as db:
                findings = await self._open_findings(db, INSTALLATION_CHECK_FAILED)
                if not enabled:
                    await self._resolve(db, findings)
                    return
                observed = {
                    f"{row.id}@{row.subject}" if row.subject is not None else row.id: row
                    for row in results
                }
                failed = {subject for subject, row in observed.items()
                          if row.severity == "required" and row.state == "fail"}
                for subject in sorted(failed):
                    await self._open(db, kind=INSTALLATION_CHECK_FAILED, subject=subject,
                                     detail=f"Required installation check {observed[subject].id} failed.")

                # An unscoped observation failure can hide previously failing subjects.
                unknown_checks = {row.id for row in results if row.subject is None and row.observation_failed}
                resolved = []
                for finding in findings:
                    subject = finding.subject
                    row = observed.get(subject)
                    if row is None:
                        if subject.partition("@")[0] not in unknown_checks:
                            resolved.append(finding)
                    elif row.severity != "required" or (subject not in failed and not row.observation_failed):
                        resolved.append(finding)
                await self._resolve(db, resolved)
        except Exception as error:
            logger.warning("Installation findings could not be recorded (%s)", type(error).__name__)

    # ---- reading ---------------------------------------------------------------------------------------

    async def team_summary_overloaded(self) -> bool | None:
        """Read the durable overload signal without running the health sweep."""
        try:
            async with self._session() as db:
                exists = select(OperationsFinding.id).where(
                    OperationsFinding.kind == TEAM_SUMMARY_OVERLOAD,
                    OperationsFinding.status == "open",
                ).exists()
                return bool(await db.scalar(select(exists)))
        except SQLAlchemyError:
            return None

    async def health(self) -> dict:
        """health, reasons and open_findings for /health. Unreadable findings are themselves degraded."""
        from app.services.installation.runner import installation_runner

        from app.services.database_writes import HEALTH_REASON, database_writes
        from app.services.host_levels import host_levels

        result = await self._bounded_findings_health()
        if database_writes.blocked:  # from memory: a blocked database stores no finding (#3796)
            result["health"] = "degraded"
            result["reasons"] = sorted({*result["reasons"], HEALTH_REASON})
        levels = host_levels.levels()
        if levels:
            critical = {key for key, level in levels.items() if level.level == "critical"}
            level = "critical" if critical else "warning"
            result["host_problem"] = {"level": level, "holding": bool(critical & host_levels.holds().held)}
            result["health"] = "degraded"
            result["reasons"] = sorted(set(result["reasons"]) | {_HOST_KINDS[item.level] for item in levels.values()})
        if installation_runner.contributes_health():
            state, checks = installation_runner.cached_checks()
            required = [check for check in checks if check.severity == "required"]
            reasons = set(result["reasons"])
            if any(check.state == "fail" for check in required):
                reasons.add(INSTALLATION_CHECK_FAILED)
            if state in {"stale", "never_stored"} or any(check.observation_failed for check in required):
                reasons.add(INSTALLATION_CHECKS_UNKNOWN)
            if reasons:
                result["health"] = "degraded"
                result["reasons"] = sorted(reasons)
        quota = github_rate_limit_service.polling_status()
        if quota is not None:
            result["github_rate_limit"] = quota
            if quota["reason"]:
                result["health"] = "degraded"
                result["reasons"] = sorted({*result["reasons"], quota["reason"]})
        return result

    async def _refresh_findings_health(self) -> dict:
        await self._sweep_team_summary_failures()
        result = await self._findings_health()
        if result["open_findings"] is not None:
            self._last_findings_reasons = tuple(reason for reason in result["reasons"] if reason in KINDS)
        return result

    async def _bounded_findings_health(self) -> dict:
        # A stuck database operation can also block cancellation. Share the one outstanding operation
        # between callers and let it finish without making a health request wait for its cleanup.
        if self._health_task is None or self._health_task.done():
            self._health_task = asyncio.create_task(self._refresh_findings_health())
        task = self._health_task
        if (await asyncio.wait({task}, timeout=HEALTH_READ_SECONDS))[0]:
            result = task.result()
            if result["open_findings"] is not None:
                return dict(result)
        return {"health": "degraded", "reasons": sorted({"findings_unreadable", *self._last_findings_reasons}),
                "open_findings": None}

    async def _findings_health(self) -> dict:
        try:
            async with self._session() as db:
                rows = (await db.execute(
                    select(OperationsFinding.kind, func.count(OperationsFinding.id))
                    .where(OperationsFinding.status == "open", _visible_finding())
                    .group_by(OperationsFinding.kind))).all()
        except OperationalError as error:
            if "no such table" in str(error.orig).lower() and await self._database_is_uninitialized():
                # A database init_db has not touched at all: there are no findings to report, and nothing to
                # degrade. An initialized database that lost only this table is NOT this case: it is unreadable.
                return {"health": "ok", "reasons": [], "open_findings": 0}
            logger.warning("operations findings could not be read for /health", exc_info=True)
            return {"health": "degraded", "reasons": ["findings_unreadable"], "open_findings": None}
        except Exception:
            logger.warning("operations findings could not be read for /health", exc_info=True)
            return {"health": "degraded", "reasons": ["findings_unreadable"], "open_findings": None}
        reasons = sorted(kind for kind, _count in rows)
        return {
            "health": "degraded" if reasons else "ok",
            "reasons": reasons,
            "open_findings": sum(count for _kind, count in rows),
        }

    async def _database_is_uninitialized(self) -> bool:
        """True only when none of the application's known tables exists. A failed check counts as no.

        Any application table present means the schema was initialized, however partially: a missing findings table
        then is a lost store, not a fresh database.
        """
        try:
            async with self._session() as db:
                names = set((await db.scalars(text("SELECT name FROM sqlite_master WHERE type = 'table'"))).all())
            return not (names & set(Base.metadata.tables))
        except Exception:
            return False

    async def findings(self, db: AsyncSession, *, limit: int = 50) -> list[OperationsFinding]:
        """Open findings first, then the most recently resolved."""
        visible = select(OperationsFinding).where(_visible_finding())
        open_rows = list((await db.scalars(visible.where(OperationsFinding.status == "open")
            .order_by(OperationsFinding.first_seen_at.desc(), OperationsFinding.id.desc()).limit(limit))).all())
        room = max(0, limit - len(open_rows))
        resolved = list((await db.scalars(visible.where(OperationsFinding.status == "resolved")
            .order_by(OperationsFinding.resolved_at.desc(), OperationsFinding.id.desc()).limit(room))).all()) if room else []
        return open_rows + resolved

    @staticmethod
    def _failed(what: str) -> None:
        logger.warning("operations detection failed (%s); the watched work is unaffected", what, exc_info=True)


operations_health_service = OperationsHealthService()
