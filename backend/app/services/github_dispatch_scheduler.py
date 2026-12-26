"""Hosted scheduler for autonomous GitHub dispatch."""
from __future__ import annotations

import asyncio
import logging
from contextvars import ContextVar, copy_context
from datetime import datetime
from time import monotonic
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from app.config import settings
from app.database import AsyncSessionLocal
from app.models.database import (
    AgentTeamPreset,
    AgentTeamSlot,
    GithubAttemptScopeRevision,
    GithubWorkItem,
    GithubWorkspace,
    TeamGithubScope,
)
from app.services.agent_mail_service import agent_mail_service
from app.services.dependency_gate import DependencyGate, GateRound
from app.services.dependency_rules import BaseTarget
from app.services.github_approval_service import github_approval_service
from app.services.github_client import GithubClient, github_client
from app.services.github_coordination_service import github_coordination_service
from app.services.github_dispatch_service import github_dispatch_service, _what_is_polled
from app.services.github_rate_limit_service import GithubRateLimited
from app.services.github_recovery_gate import (
    GithubRecoveryOnlyAttempt,
    configured_recovery_only_attempt,
)
from app.services.github_verification_service import github_verification_service
from app.services.github_work_item_disposition_service import pending_dispatch_allowed
from app.services.github_watcher_service import github_watcher_service
from app.services.operations_health_service import operations_health_service
from app.services.ready_list_service import ReadyList
from app.services.repository_identity import refresh_names
from app.services.wake_followup_service import wake_followup_service

logger = logging.getLogger(__name__)

_JOB_PREFIX = "github-dispatch:"
_WATCH_JOB = "github-dispatch-watch"  # not with the prefix: it is not the job of a repository

# #3185: a round that hangs must end, and it stops as in a crash. The limit is the longer one of these two. The longest
# healthy rounds took up to 4 minutes, with an interval of 2.
ROUND_LIMIT_SECONDS = 1800
ROUND_LIMIT_INTERVALS = 15
CANCEL_AGAIN_SECONDS = 30
RECORD_LIMIT_SECONDS = 60  # to store what happened, after a round or for the watch
OVERDUE_INTERVALS = 3      # without the end of a round


# #1148: the stage a repo run is in, per task, so a poll failure finding says where it failed.
_poll_stage: ContextVar[str | None] = ContextVar("poll_stage", default=None)


class _LastEnd(NamedTuple):
    """When the last round of a repository ended, or when its polling started if none has."""

    clock: float
    at: datetime
    ended: bool


class GithubDispatchScheduler:
    def __init__(
        self,
        scheduler=None,
        *,
        interval_seconds: int | None = None,
        watcher=github_watcher_service,
        dispatch=github_dispatch_service,
        verification=github_verification_service,
        dependencies: DependencyGate | None = None,
    ) -> None:
        self.scheduler = scheduler
        self.interval_seconds = interval_seconds or settings.github_dispatch_interval_seconds
        self.watcher = watcher
        self.dispatch = dispatch
        self.verification = verification
        self.dependencies = dependencies  # None until DP-D17: links hold nothing
        self.recovery_only_attempt = configured_recovery_only_attempt()
        self._rounds: dict[str, _LastEnd] = {}  # by the job of a repository that is polled now
        self._clock = monotonic

    def _ensure_scheduler(self):
        if self.scheduler is None:
            from apscheduler.schedulers.asyncio import AsyncIOScheduler

            self.scheduler = AsyncIOScheduler()
        return self.scheduler

    async def start(self) -> None:
        scheduler = self._ensure_scheduler()
        async with AsyncSessionLocal() as db:
            await self.sync_jobs(db)
        scheduler.add_job(self.check_rounds, "interval", seconds=self.interval_seconds, id=_WATCH_JOB,
                          replace_existing=True, max_instances=1, coalesce=True, misfire_grace_time=None)
        if not getattr(scheduler, "running", False):
            scheduler.start()

    async def shutdown(self) -> None:
        if self.scheduler is not None and getattr(self.scheduler, "running", False):
            self.scheduler.shutdown(wait=False)

    async def sync_jobs(self, db: AsyncSession) -> None:
        scheduler = self._ensure_scheduler()
        query = (
            select(TeamGithubScope.repo_owner, TeamGithubScope.repo_name)
            .join(AgentTeamPreset, AgentTeamPreset.id == TeamGithubScope.preset_id)
            .where(
                TeamGithubScope.enabled.is_(True),
                AgentTeamPreset.autonomy_enabled.is_(True),
            )
            .distinct()
        )
        if self.recovery_only_attempt is not None:
            query = query.where(TeamGithubScope.id == self.recovery_only_attempt.scope_id)
        rows = (await db.execute(query)).all()
        desired = {self._job_id(owner, repo): (owner, repo) for owner, repo in rows}
        existing = {
            job.id
            for job in scheduler.get_jobs()
            if getattr(job, "id", "").startswith(_JOB_PREFIX)
        }
        for stale_id in existing - set(desired):
            scheduler.remove_job(stale_id)
            self._rounds.pop(stale_id, None)
        for job_id, (owner, repo) in desired.items():
            if job_id in existing:
                continue
            scheduler.add_job(
                self.run_repo_job,
                "interval",
                seconds=self.interval_seconds,
                id=job_id,
                args=[owner, repo],
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                # A late run starts late and is not skipped (the default limit is 1 s, #3046).
                misfire_grace_time=None,
            )
            self._rounds[job_id] = _LastEnd(self._clock(), datetime.utcnow(), ended=False)

    async def run_repo_job(self, owner: str, repo: str) -> None:
        _poll_stage.set("start")
        try:
            await self._run_within_limit(owner, repo)
        except GithubRateLimited:
            # The shared window is already visible in health. This was not a completed or rolled-back poll.
            return
        except Exception as error:
            logger.exception("Autonomous GitHub dispatch job failed for %s/%s", owner, repo)
            # #941: the session was discarded with everything it had not committed; say so once.
            async with asyncio.timeout(RECORD_LIMIT_SECONDS):
                await operations_health_service.record_poll_failure(owner, repo, error, _poll_stage.get())
        finally:
            job_id = self._job_id(owner, repo)
            if job_id in self._rounds:  # the round itself can have ended the polling of its repository
                self._rounds[job_id] = _LastEnd(self._clock(), datetime.utcnow(), ended=True)

    def _round_limit(self) -> float:
        return max(ROUND_LIMIT_SECONDS, ROUND_LIMIT_INTERVALS * self.interval_seconds)

    async def _run_within_limit(self, owner: str, repo: str) -> None:
        """Run one round, and return only when it has ended: a repository never has two.

        One cancellation is not enough, so this is no ``asyncio.timeout``. Python drops an exception inside a clean-up
        of its garbage collector, also a cancellation, and the round goes on. A late round is never a success.
        """
        late_in = None  # the stage at the limit

        async def run() -> None:
            async with AsyncSessionLocal() as db:
                await self.run_repo_once(db, owner, repo)
                if late_in is None:
                    _poll_stage.set("sync_jobs")
                    await self.sync_jobs(db)
            if late_in is None:
                _poll_stage.set("record_success")
                await operations_health_service.record_poll_success(owner, repo)

        limit, context = self._round_limit(), copy_context()  # the stage of the round, for its failure
        work = asyncio.create_task(run(), context=context)
        try:
            ended, _ = await asyncio.wait({work}, timeout=limit)
            if not ended:
                late_in = context[_poll_stage]
                logger.error("The dispatch round of %s/%s did not end within %s seconds (stage %s)",
                             owner, repo, limit, late_in)
            while not ended:
                work.cancel()
                ended, _ = await asyncio.wait({work}, timeout=CANCEL_AGAIN_SECONDS)
            if late_in is not None:
                raise TimeoutError from (None if work.cancelled() else work.exception())
            work.result()
        finally:
            work.cancel()  # when this job itself is stopped
            _poll_stage.set(late_in or context[_poll_stage])

    async def check_rounds(self) -> None:
        """Report each repository whose rounds do not end. A round that hangs cannot do this itself."""
        now, limit = self._clock(), OVERDUE_INTERVALS * self.interval_seconds
        overdue, unknown = {}, set()
        for job_id, last in self._rounds.items():
            repository, at = job_id.removeprefix(_JOB_PREFIX), f"{last.at:%Y-%m-%d %H:%M:%S} UTC"
            if not last.ended:
                unknown.add(repository)
            if now - last.clock > limit:
                since = f"for {limit} seconds. The last one ended" if last.ended else "since the polling started"
                overdue[repository] = f"No dispatch round of {repository} has ended {since} at {at}."
        async with asyncio.timeout(RECORD_LIMIT_SECONDS):
            await operations_health_service.record_overdue_rounds(overdue, unknown)

    async def run_repo_once(
        self,
        db: AsyncSession,
        owner: str,
        repo: str,
        *,
        client: GithubClient | None = None,
        launcher=None,
        classify=None,
    ) -> None:
        client = client or github_client
        if isinstance(client, GithubClient):
            client.require_poll_available()
        scopes = (
            await db.execute(
                select(TeamGithubScope)
                .join(AgentTeamPreset, AgentTeamPreset.id == TeamGithubScope.preset_id)
                .where(
                    TeamGithubScope.repo_owner == owner,
                    TeamGithubScope.repo_name == repo,
                    TeamGithubScope.enabled.is_(True),
                    AgentTeamPreset.autonomy_enabled.is_(True),
                )
                .order_by(TeamGithubScope.id)
            )
        ).scalars().all()
        await db.commit()
        if self.recovery_only_attempt is not None:
            await self._run_recovery_only(db, scopes, client=client)
            return
        teams_to_observe: set[int] = set()
        # Rollback in an isolated stage expires every ORM object in the session.
        for scope_id in [scope.id for scope in scopes]:
            if not await self._scope_remains_autonomous(db, scope_id):
                continue
            scope, _slots = await self._reload_scope_context(db, scope_id)
            preset_id, polled = scope.preset_id, _what_is_polled(scope)
            gate = {} if self.dependencies is None else {"dependencies": self.dependencies}
            _poll_stage.set("poll_scope")
            reading = await self.watcher.poll_scope(db, scope, client, **gate)
            await db.commit()
            if isinstance(client, GithubClient):
                client.require_poll_available()
            if not await self._scope_remains_autonomous(db, scope_id):
                continue
            scope, slots = await self._reload_scope_context(db, scope_id)
            if gate:
                # Without a reading of this very scope nothing was decided, so an empty list starts nothing.
                gate_round = GateRound(ReadyList({}, {}, frozenset(), datetime.utcnow()),
                                       BaseTarget("", None, scope.base_ref, None), client)
                if reading and _what_is_polled(scope) == polled:
                    _poll_stage.set("evaluate_dependencies")
                    await refresh_names(db, client)  # the facts need the numbers of the repositories
                    decided = await self.dependencies.evaluate_scope(db, scope, client, *reading)
                    await db.commit()
                    if isinstance(client, GithubClient):
                        client.require_poll_available()
                    if not await self._scope_remains_autonomous(db, scope_id):
                        continue
                    scope, slots = await self._reload_scope_context(db, scope_id)
                    if _what_is_polled(scope) == polled:
                        gate_round = decided
                gate = {"gate_round": gate_round}
            issues_by_number = {} if gate else await self._pending_issues_by_number(db, scope, client)
            issue_labels_by_number = {
                number: [label["name"] for label in issue.get("labels", []) if "name" in label]
                for number, issue in issues_by_number.items()
            }
            _poll_stage.set("dispatch_pending")
            await self.dispatch.dispatch_pending(
                db,
                scope,
                slots,
                client=client,
                classify=classify,
                launcher=launcher,
                issue_labels_by_number=issue_labels_by_number,
                issue_details_by_number=issues_by_number,
                require_autonomy=True,
                **gate,
            )
            await db.commit()
            if not await self._scope_remains_autonomous(db, scope_id):
                continue
            scope, slots = await self._reload_scope_context(db, scope_id)
            _poll_stage.set("monitor_dispatched")
            await self.dispatch.monitor_dispatched(db, scope, slots)
            await db.commit()
            if not await self._scope_remains_autonomous(db, scope_id):
                continue
            scope, slots = await self._reload_scope_context(db, scope_id)
            _poll_stage.set("monitor_continuation")
            await self.dispatch.monitor_continuation(db, scope, slots)
            await db.commit()
            if not await self._scope_remains_autonomous(db, scope_id):
                continue
            scope, _slots = await self._reload_scope_context(db, scope_id)
            _poll_stage.set("verification")
            await self.verification.process_scope(db, scope, client=client)
            await db.commit()
            # #941: detection runs after the commit, in sessions of its own, and never raises.
            await operations_health_service.record_verification_skips(
                scope_id, set(getattr(self.verification, "skipped_item_ids", ())))
            await operations_health_service.sweep_verifying_after_merge(
                scope_id, owner, repo, client)
            if not await self._scope_remains_autonomous(db, scope_id):
                continue
            scope, slots = await self._reload_scope_context(db, scope_id)
            _poll_stage.set("monitor_recovery")
            await self.dispatch.monitor_recovery(db, scope, slots)
            await db.commit()
            if not await self._scope_remains_autonomous(db, scope_id):
                continue
            scope, _slots = await self._reload_scope_context(db, scope_id)
            _poll_stage.set("remind_held_leases")
            await self.dispatch.remind_held_leases(db, scope)
            await db.commit()
            await operations_health_service.record_assigned_mail_wakes(scope_id, self.interval_seconds)
            # Backlog assessment is advisory and cannot wedge verification/recovery.
            if await self._scope_remains_autonomous(db, scope_id):
                coordination_scope_id = scope_id
                teams_to_observe.add(preset_id)
                try:
                    await github_coordination_service.reconcile(db, coordination_scope_id, client)
                except Exception as error:
                    await db.rollback()
                    logger.warning("backlog_coordination_failed scope=%s error_type=%s",
                                   coordination_scope_id, type(error).__name__)
                try:
                    from app.services.campaign_design_review_service import (
                        reconcile_scope,
                    )

                    await reconcile_scope(db, coordination_scope_id, client)
                except Exception as error:  # noqa: BLE001  (design evidence must leave dispatch running)
                    await db.rollback()
                    logger.warning("campaign_design_review_failed scope=%s error_type=%s",
                                   coordination_scope_id, type(error).__name__)
                try:
                    from app.services.github_owner_followup_service import github_owner_followup_service
                    await github_owner_followup_service.poll(db, coordination_scope_id)
                except Exception as error:
                    await db.rollback()
                    logger.warning("owner_followup_failed scope=%s error_type=%s",
                                   coordination_scope_id, type(error).__name__)
        # #1059: a delivered wake with no activity is repeated once. It never fails the poll.
        _poll_stage.set("wake_followup")
        await wake_followup_service.tick(db)
        _poll_stage.set("team_observation")
        for preset_id in sorted(teams_to_observe):
            await self._record_team_observation(db, preset_id)

    async def _record_team_observation(self, db: AsyncSession, preset_id: int) -> None:
        from app.services.agent_team_supervisor_service import observe_supervisor
        from app.services.github_team_idle_service import github_team_idle_service

        bind = db.bind
        engine = bind.engine if isinstance(bind, AsyncConnection) else bind
        sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        try:
            async with sessions() as observation_db:
                async with asyncio.timeout(10):
                    enabled = await observation_db.scalar(select(AgentTeamPreset.autonomy_enabled)
                        .where(AgentTeamPreset.id == preset_id))
                    if enabled:
                        await observe_supervisor(observation_db, preset_id)
                        await github_team_idle_service.projection(observation_db, preset_id, record_input_waits=True)
        except (TimeoutError, OSError, ValueError, SQLAlchemyError) as error:
            logger.warning("team_observation_record_failed preset=%s error_type=%s", preset_id, type(error).__name__)

    async def _run_recovery_only(
        self,
        db: AsyncSession,
        scopes: list[TeamGithubScope],
        *,
        client: GithubClient,
    ) -> None:
        attempt = self.recovery_only_attempt
        if attempt is None:
            return
        scope = next((scope for scope in scopes if scope.id == attempt.scope_id), None)
        if scope is None or not await self._recovery_only_target_current(db, attempt):
            return
        await agent_mail_service.sync_observed_sessions(db, strict=True)
        await db.commit()
        for stage in ("continuation", "verification", "recovery"):
            _poll_stage.set(f"recovery_only_{stage}")  # #1148: a recovery-only failure names its stage too
            if not await self._recovery_only_target_current(db, attempt):
                return
            scope, slots = await self._reload_scope_context(db, attempt.scope_id)
            if stage == "continuation":
                await self.dispatch.monitor_continuation(
                    db, scope, slots, recovery_only_attempt=attempt
                )
            elif stage == "verification":
                await self.verification.process_scope(
                    db, scope, client=client, recovery_only_attempt=attempt
                )
            else:
                await self.dispatch.monitor_recovery(
                    db, scope, slots, recovery_only_attempt=attempt
                )
            await db.commit()

    async def _recovery_only_target_current(
        self,
        db: AsyncSession,
        attempt: GithubRecoveryOnlyAttempt,
        *,
        require_autonomy: bool = True,
    ) -> bool:
        autonomy_requirement = (
            (AgentTeamPreset.autonomy_enabled.is_(True),)
            if require_autonomy
            else ()
        )
        target = (
            await db.execute(
                select(
                    GithubWorkspace.id.label("workspace_id"),
                    GithubWorkspace.lease_token,
                    GithubWorkItem.owner_slot_id,
                )
                .join(GithubWorkItem, GithubWorkspace.leased_item_id == GithubWorkItem.id)
                .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
                .join(AgentTeamPreset, AgentTeamPreset.id == TeamGithubScope.preset_id)
                .where(
                    *attempt.item_filters(),
                    GithubWorkItem.owner_slot_id.is_not(None),
                    GithubWorkItem.dispatch_status.in_(
                        (
                            "escalated",
                            "dispatched",
                            "verifying",
                            "ready_for_review",
                            "awaiting_human_review",
                        )
                    ),
                    TeamGithubScope.enabled.is_(True),
                    TeamGithubScope.continuation_enabled.is_(True),
                    TeamGithubScope.merge_policy == "human",
                    *autonomy_requirement,
                    GithubWorkspace.scope_id == attempt.scope_id,
                    GithubWorkspace.lease_token.is_not(None),
                    GithubWorkspace.leased_at.is_not(None),
                )
            )
        ).one_or_none()
        if target is None:
            return False
        revision = (
            await db.execute(
                select(
                    GithubAttemptScopeRevision.expected_workspace_id,
                    GithubAttemptScopeRevision.expected_lease_token_hash,
                    GithubAttemptScopeRevision.owner_slot_id,
                )
                .where(
                    GithubAttemptScopeRevision.work_item_id == attempt.work_item_id,
                    GithubAttemptScopeRevision.dispatch_nonce == attempt.dispatch_nonce,
                )
                .order_by(GithubAttemptScopeRevision.revision.desc())
                .limit(1)
            )
        ).one_or_none()
        return bool(
            revision is not None
            and revision.expected_workspace_id == target.workspace_id
            and revision.owner_slot_id == target.owner_slot_id
            and github_approval_service.lease_token_matches(
                target.lease_token, revision.expected_lease_token_hash
            )
        )

    async def _scope_remains_autonomous(
        self,
        db: AsyncSession,
        scope_id: int,
    ) -> bool:
        return (
            await db.scalar(
                select(TeamGithubScope.id)
                .join(
                    AgentTeamPreset,
                    AgentTeamPreset.id == TeamGithubScope.preset_id,
                )
                .where(
                    TeamGithubScope.id == scope_id,
                    TeamGithubScope.enabled.is_(True),
                    AgentTeamPreset.autonomy_enabled.is_(True),
                )
            )
        ) is not None

    async def _reload_scope_context(
        self,
        db: AsyncSession,
        scope_id: int,
    ) -> tuple[TeamGithubScope, list[AgentTeamSlot]]:
        scope = (
            await db.execute(
                select(TeamGithubScope)
                .where(TeamGithubScope.id == scope_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        slots = (
            await db.execute(
                select(AgentTeamSlot)
                .where(AgentTeamSlot.preset_id == scope.preset_id)
                .order_by(AgentTeamSlot.position, AgentTeamSlot.id)
                .execution_options(populate_existing=True)
            )
        ).scalars().all()
        return scope, list(slots)

    async def _pending_issues_by_number(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        client: GithubClient,
    ) -> dict[int, dict]:
        pending_numbers = (
            await db.execute(
                select(GithubWorkItem.issue_number).where(
                    GithubWorkItem.scope_id == scope.id,
                    GithubWorkItem.dispatch_status == "pending",
                    pending_dispatch_allowed(),
                )
            )
        ).scalars().all()
        if not pending_numbers:
            return {}
        issues = await client.get_issues_by_number(
            scope.repo_owner,
            scope.repo_name,
            list(pending_numbers),
        )
        return issues

    def _job_id(self, owner: str, repo: str) -> str:
        return f"{_JOB_PREFIX}{owner}/{repo}"


github_dispatch_scheduler = GithubDispatchScheduler()
