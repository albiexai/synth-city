"""Collect existing team signals. This read grants no execution authority."""
from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, get_args

from sqlalchemy import and_, func, or_, select, tuple_
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection, async_sessionmaker
from mcp_shim.work_remaining_protocol import MAX_AGE

from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, GithubApprovalRequest, GithubBacklogCoordination, GithubOwnerObservationPause,
    GithubWorkItem, GithubWorkspace, MailExternalActor, MailMessage, MailTeamMember, TeamGithubScope,
)
from app.models.factory_schemas import (
    AgentTeamSummaryResponse, TeamRemainingWork, TeamSummaryAttention, TeamSummaryHumanAction,
    TeamRequiredCIUnreadable, TeamSummaryActivityReason, TeamSummaryCoverageReason, TeamWaitingInput,
)
from app.models.schemas import MAIL_REQUEST_KINDS, AgentActivityObservation, UnansweredRequestView
from app.services.github_coordination_service import hold_code
from app.services.github_dispatch_service import ESCALATION_REASONS
from app.services.github_operator_attention_service import github_operator_attention_service
from app.services.github_work_item_disposition_service import disposition_condition
from app.services.github_operator_context_service import bind_attempt
from app.services.github_work_progress_service import github_work_progress_service
from app.services.agent_team_campaign_service import agent_team_campaign_service
from app.services import required_ci_attention
from app.services.dependency_projection import Reader
from app.services.dependency_problems_service import ProblemReading, problems_for, read_problems
from app.services.agent_team_supervisor_service import (
    active_team_key_subquery, clean_note, supervisor_observation, team_needs_no_supervision,
)
from app.services.operations_health_service import (
    PLAN_UNACKNOWLEDGED, operations_health_service, unacknowledged_plans,
)
from app.services.team_observation_flight import TeamObservationFlights
from app.services.work_item_states import ATTENTION_STATUSES, FINISHED_STATUSES

if TYPE_CHECKING:
    from app.services.agent_activity_service import ActivityBinding

_ACTORS = ("owner", "leader", "operator", "controller", "reviewer")
_KINDS = {"review_pr", "merge_pr", "inspect_attempt", "inspect_checkpoint", "milestone_acceptance",
          "pilot_decision", "scope_clarification", "provide_evidence"}
_STATES = {"requested", "context_pending", "waiting_for_prerequisites", "historical", "resolved",
           "head_changed", "pr_unavailable", "pr_identity_unavailable"}
_LEGACY_OBSERVATION_PAUSE_REASON = "owner_observation_pause"
_INSPECTION_REASONS = ESCALATION_REASONS | {_LEGACY_OBSERVATION_PAUSE_REASON}
_ACTIVITY_REASONS = frozenset(get_args(TeamSummaryActivityReason))
_SUMMARY_VALIDITY_SECONDS = 30
_SUMMARY_CACHE_SECONDS = 10
_SUMMARY_CACHE_ENTRIES = 128
_SCOPED_SOURCE_ATTEMPTS = 3
logger = logging.getLogger(__name__)


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _quiet_live_member(entry: AgentActivityObservation, bindings: Sequence[ActivityBinding], now: datetime) -> bool:
    # These reasons come from an observer that checked the live process on the authenticated binding.
    if not bindings or entry.waiting_input is not None:
        return False
    if entry.reason == "native_event_stale":
        return True
    if entry.reason != "no_native_event":
        return False

    from app.services.agent_activity_service import _WORK_FRESHNESS_SECONDS, _process_started_at

    cutoff = now - timedelta(seconds=_WORK_FRESHNESS_SECONDS)
    observed_at = entry.observed_at
    return (observed_at is None or _utc(observed_at) < cutoff) and all(
        _process_started_at(binding.pane_start) < cutoff
        and (binding.registered_at is None or _utc(binding.registered_at) < cutoff)
        for binding in bindings
    )


def _log_observation_error(preset_id: int, source: str, error: Exception) -> None:
    # SQLAlchemy's full exception contains statements and parameters.
    detail = error.orig if isinstance(error, OperationalError) else error
    message = clean_note(str(detail))
    if not message:
        message = "observation deadline exceeded" if isinstance(error, TimeoutError) else "no diagnostic message"
    logger.warning("Team %s summary observation at %s: %s: %s", preset_id, source, type(error).__name__, message)


class _FilterMatch:
    """Which rows of one team a Repository and Assigned-harness filter keeps (#1141, #1142).

    scope_id keeps rows of that repository. provider keeps rows whose owner slot has that harness (a work item's
    owner, a reminder's or waiting member's slot); a repository row with no owner has no harness and is dropped.
    A team-level row (no scope, no owner) shows only when the team owns the repository and has a slot of that harness.
    """

    def __init__(self, scope_id, provider, team_scopes, slots, owners):
        self.scope_id, self.provider = scope_id, provider
        self.team_scopes, self.slots, self.owners = team_scopes, slots, owners

    @property
    def team_matches(self):
        return ((self.scope_id is None or self.scope_id in self.team_scopes)
                and (self.provider is None or self.provider in self.slots.values()))

    def visible(self, scope, work_item_id=None, slot_id=None):
        if self.scope_id is not None:
            # A row without a scope belongs to the team: it shows only when the team owns the repository.
            if scope is None and self.scope_id not in self.team_scopes or scope is not None and scope != self.scope_id:
                return False
        if self.provider is None:
            return True
        owner = slot_id if slot_id is not None else self.owners.get(work_item_id)
        if owner is not None:
            return self.slots.get(owner) == self.provider
        # Team-level rows follow the configured roster; a repository row without an owner has no harness.
        return scope is None and work_item_id is None and self.provider in self.slots.values()


@dataclass
class _PublicationFence:
    snapshot: tuple | None = None
    native: dict | None = None
    native_busy: bool = False
    initial_decisions: tuple | None = None
    retry_source: bool = False


@dataclass(frozen=True)
class _ScopedFence:
    decisions: tuple
    requests: tuple


def _changed_source(before, after, work_item_id, *, decision_changed=False):
    if before == after and not decision_changed:
        return None
    attributed = None
    if work_item_id is not None and not decision_changed and before[:2] == after[:2]:
        previous, current = before[6], after[6]
        if (previous.decisions == current.decisions
                and tuple(row for row in previous.requests if row[2] != work_item_id)
                == tuple(row for row in current.requests if row[2] != work_item_id)):
            attributed = work_item_id
    return TeamSummaryCoverageReason(code="source_changed", work_item_id=attributed)


@dataclass
class _CachedSummary:
    result: AgentTeamSummaryResponse
    fence: _PublicationFence
    expires_at: float
    problems: ProblemReading | None = None  # as it was read, for every reader: only ``_for_reader`` shows it


class TeamSummaryBusy(Exception):
    """The request spent its observation budget waiting for another scope."""


def _summary_engine(db):
    bind = db.bind
    return bind.engine if isinstance(bind, AsyncConnection) else bind


def _for_reader(result, problems: ProblemReading | None, reader: Reader | None):
    """The answer of one reader, never kept in the cache. Without a reading or a reader it says nothing of problems."""
    if problems is None or reader is None:
        return result
    shown, count = problems_for(problems, reader)
    return result.model_copy(update={"dependency_problems": shown, "dependency_problem_count": count})


def _incomplete_summary(result, reason, current_hold, *, work_item_id=None, scoped=False):
    coverage = list(result.coverage_reason)
    if not any(row.code == reason for row in coverage):
        coverage.append(TeamSummaryCoverageReason(code=reason, work_item_id=work_item_id))
    scope_updates = {}
    if scoped and reason == "source_changed":
        stall = UnansweredRequestView(complete=False, reason="fence_changed")
        if result.supervisor_observation is not None:
            scope_updates["supervisor_observation"] = result.supervisor_observation.model_copy(update={
                "unanswered_requests": stall,
            })
        scope_updates["attention"] = [row for row in result.attention if row.code not in {
            "unanswered_request", "unanswered_request_incomplete", "team_idle",
        }] + [TeamSummaryAttention(code="unanswered_request_incomplete", coverage_reason=stall.reason)]
    return result.model_copy(update={
        "coverage_complete": False, "coverage_reason": coverage,
        "hold_code": current_hold, "next_actor_coverage_complete": False,
        "waiting_input": None,
        **scope_updates,
        "remaining_work": result.remaining_work.model_copy(update={
            "state": "unknown", "confidence": "unknown",
            "effort_low_minutes": None, "effort_high_minutes": None,
            "reason": "context_changed" if reason == "source_changed" else "observation_incomplete",
        }),
    })


class AgentTeamSummaryService:
    def __init__(self, *, progress=None, attention=None, campaign=None, observation_seconds=8, item_limit=64):
        self.read_progress = progress.summary if progress is not None else partial(
            github_work_progress_service.summary, validity_seconds=_SUMMARY_VALIDITY_SECONDS, record_snapshot=False)
        self.attention = attention or github_operator_attention_service
        self.campaign = campaign or agent_team_campaign_service
        self.observation_seconds = min(8, max(0.001, observation_seconds))
        self.item_limit = min(64, max(1, item_limit))
        self._cache = OrderedDict()
        self._flights = TeamObservationFlights[_CachedSummary | None]()
        self._fresh_after = {}
        self._clock = lambda: asyncio.get_running_loop().time()

    async def _matcher(self, db, preset_id, scope_id, provider):
        if scope_id is None and provider is None:
            return None
        team_scopes = set((await db.execute(
            select(TeamGithubScope.id).where(TeamGithubScope.preset_id == preset_id))).scalars())
        slots = {row.id: row.provider for row in (await db.execute(
            select(AgentTeamSlot.id, AgentTeamSlot.provider).where(AgentTeamSlot.preset_id == preset_id))).all()}
        owners = {row.id: row.owner_slot_id for row in (await db.execute(
            select(GithubWorkItem.id, GithubWorkItem.owner_slot_id).join(
                TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id).where(
                TeamGithubScope.preset_id == preset_id))).all()}
        return _FilterMatch(scope_id, provider, team_scopes, slots, owners)

    async def _snapshot(self, db, preset_id, scope_id=None, provider=None, *, work_item_id=None):
        team = (await db.execute(select(AgentTeamPreset.id, AgentTeamPreset.description,
            AgentTeamPreset.parent_issue_url, AgentTeamPreset.autonomy_enabled, AgentTeamPreset.updated_at,
            AgentTeamPreset.backlog_milestone, AgentTeamPreset.planned_decisions,
            AgentTeamPreset.supervisor_actor_id, AgentTeamPreset.supervisor_checked_at,
            AgentTeamPreset.supervisor_binding_source,
            AgentTeamPreset.supervisor_next_check_at, AgentTeamPreset.supervisor_grace_seconds,
            AgentTeamPreset.supervisor_note, AgentTeamPreset.supervisor_observed_status,
            AgentTeamPreset.supervisor_binding_version, active_team_key_subquery().label("team_context_key"),
            MailExternalActor.display_name.label("supervisor_display_name"))
            .outerjoin(MailExternalActor, MailExternalActor.id == AgentTeamPreset.supervisor_actor_id)
            .where(AgentTeamPreset.id == preset_id))).one_or_none()
        if team is None:
            return None
        scopes = tuple((await db.execute(select(TeamGithubScope.id, TeamGithubScope.repo_owner,
            TeamGithubScope.repo_name, TeamGithubScope.merge_policy, TeamGithubScope.enabled,
            TeamGithubScope.updated_at).where(TeamGithubScope.preset_id == preset_id)
            .order_by(TeamGithubScope.id).limit(33))).all())
        selected = (select(GithubWorkItem).join(TeamGithubScope,
            TeamGithubScope.id == GithubWorkItem.scope_id).where(TeamGithubScope.preset_id == preset_id,
            GithubWorkItem.dispatch_status.not_in(FINISHED_STATUSES), ~disposition_condition()))
        # #1142: a repository or harness filter narrows the unfinished items themselves, so remaining work, next
        # actors and coverage are computed over the same work. A harness keeps only owned work.
        if scope_id is not None:
            selected = selected.where(GithubWorkItem.scope_id == scope_id)
        if work_item_id is not None:
            selected = selected.where(GithubWorkItem.id == work_item_id)
        if provider is not None:
            selected = selected.join(AgentTeamSlot, AgentTeamSlot.id == GithubWorkItem.owner_slot_id).where(
                AgentTeamSlot.preset_id == preset_id, AgentTeamSlot.provider == provider)
        count = await db.scalar(select(func.count()).select_from(selected.subquery()))
        # Private bindings exist only in the local equality check. Never serialize them.
        items = tuple((await db.execute(selected.with_only_columns(
            GithubWorkItem.id, GithubWorkItem.scope_id, GithubWorkItem.issue_number,
            GithubWorkItem.dispatch_status, GithubWorkItem.escalation_reason, GithubWorkItem.dispatch_nonce,
            GithubWorkItem.owner_slot_id, GithubWorkItem.active_scope_revision, GithubWorkItem.attempt_phase,
            GithubWorkItem.dispatch_head_ref, GithubWorkItem.last_verified_sha, GithubWorkItem.updated_at,
            GithubWorkItem.checks_unavailable_since, GithubWorkItem.checks_unavailable_reason,
            GithubWorkspace.id.label("workspace_id"), GithubWorkspace.lease_token,
            GithubWorkspace.leased_at, GithubWorkspace.path,
        ).outerjoin(GithubWorkspace, GithubWorkspace.leased_item_id == GithubWorkItem.id)
            .order_by(GithubWorkItem.id).limit(self.item_limit + 1))).all())
        pending_approvals = (select(GithubApprovalRequest.id, GithubApprovalRequest.status,
            GithubApprovalRequest.dispatch_nonce, GithubApprovalRequest.approval_round)
            .join(GithubWorkItem, GithubWorkItem.id == GithubApprovalRequest.work_item_id)
            .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
            .where(TeamGithubScope.preset_id == preset_id, GithubApprovalRequest.status == "pending",
                   ~disposition_condition()))
        if work_item_id is not None:
            pending_approvals = pending_approvals.where(GithubApprovalRequest.work_item_id == work_item_id)
        approvals = tuple((await db.execute(pending_approvals.order_by(GithubApprovalRequest.id).limit(65))).all())
        # A repository or harness filter cannot prove that an excluded slot has no work.
        owners_with_work = select(GithubWorkItem.owner_slot_id).join(TeamGithubScope,
            TeamGithubScope.id == GithubWorkItem.scope_id).outerjoin(
            GithubWorkspace, GithubWorkspace.leased_item_id == GithubWorkItem.id).where(
            TeamGithubScope.preset_id == preset_id, GithubWorkItem.owner_slot_id.is_not(None),
            or_(and_(GithubWorkItem.dispatch_status.not_in(FINISHED_STATUSES), ~disposition_condition()),
                GithubWorkspace.id.is_not(None)))
        pending_recipients = select(MailTeamMember.team_slot_id).join(
            MailMessage, MailMessage.recipient_member_id == MailTeamMember.id).where(
            MailTeamMember.team_preset_id == preset_id, MailTeamMember.team_slot_id.is_not(None),
            MailMessage.kind.in_(MAIL_REQUEST_KINDS), MailMessage.request_status == "pending")
        if work_item_id is not None:
            from app.services.mail_request_stall_service import mail_request_stall_service

            owners_with_work = owners_with_work.where(GithubWorkItem.id == work_item_id)
            pending_recipients = pending_recipients.where(mail_request_stall_service.request_scope_filter(work_item_id))
        occupied_slots = frozenset((await db.execute(owners_with_work.union(pending_recipients))).scalars())
        snapshot = team, scopes, items, count, approvals, occupied_slots
        if work_item_id is None:
            return snapshot
        return (*snapshot, await self._scoped_fence(db, preset_id, scopes, work_item_id))

    async def _scoped_fence(self, db, preset_id, scopes, work_item_id):
        from app.services.mail_request_stall_service import mail_request_stall_service

        coordination = GithubBacklogCoordination
        # A poll can update the row version without changing the current assessment or any action.
        assessments = tuple(await db.execute(select(coordination.scope_id, coordination.enabled,
            coordination.policy_revision, coordination.assessment_revision, coordination.generation,
            coordination.request_sequence, coordination.error_code).where(
            coordination.scope_id.in_(row.id for row in scopes[:32])).order_by(coordination.scope_id)))
        dispatch = await self.attention.dispatch_snapshot(db, [SimpleNamespace(**row._mapping) for row in scopes[:32]])
        decisions = (await self._pauses(db, preset_id), assessments, dispatch["complete"], dispatch["actions"],
                     dispatch.get("continuation_deadline"))
        requests = await mail_request_stall_service.request_fence(db, preset_id, work_item_id)
        return _ScopedFence(decisions, requests)

    async def _pauses(self, db, preset_id):
        return tuple((await db.execute(select(GithubOwnerObservationPause.id,
            GithubOwnerObservationPause.work_item_id, GithubOwnerObservationPause.paused_at,
            GithubOwnerObservationPause.resume_deadline, GithubWorkItem.scope_id, GithubWorkItem.issue_number)
            .join(GithubWorkItem, GithubWorkItem.id == GithubOwnerObservationPause.work_item_id)
            .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
            .where(TeamGithubScope.preset_id == preset_id, GithubOwnerObservationPause.status == "paused",
                   GithubWorkItem.dispatch_status == "escalated",
                   GithubWorkItem.escalation_reason == _LEGACY_OBSERVATION_PAUSE_REASON,
                   ~disposition_condition())
            .order_by(GithubOwnerObservationPause.id).limit(65))).all())

    async def _inspection_reasons(self, db, preset_id, actions, dispatch_nonces):
        keys = {
            (action["scope_id"], action["issue_number"], action["work_item_id"], action["dispatch_epoch"])
            for action in actions
            if action["kind"] == "inspect_attempt" and action["state"] in {"requested", "context_pending"}
            and action.get("assessment_current") is True and action.get("work_item_id") in dispatch_nonces
            and action.get("dispatch_epoch")
        }
        if not keys:
            return {}
        # The visible inspections have their own cap. Pending progress rows cannot crowd this read out.
        rows = (await db.execute(select(
            GithubWorkItem.id, GithubWorkItem.scope_id, GithubWorkItem.issue_number,
            GithubWorkItem.dispatched_at, GithubWorkItem.created_at, GithubWorkItem.approval_round_count,
            GithubWorkItem.active_scope_revision, GithubWorkItem.dispatch_nonce, GithubWorkItem.escalation_reason,
        ).join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id).where(
            TeamGithubScope.preset_id == preset_id,
            GithubWorkItem.id.in_({key[2] for key in keys}),
            GithubWorkItem.dispatch_status.in_(ATTENTION_STATUSES), ~disposition_condition(),
        ))).all()
        reasons = {}
        for row in rows:
            if row.dispatch_nonce != dispatch_nonces[row.id] or row.escalation_reason not in _INSPECTION_REASONS:
                continue
            binding = {}
            bind_attempt(binding, row)
            key = (row.scope_id, row.issue_number, row.id, binding["dispatch_epoch"])
            if key in keys:
                reasons[key] = row.escalation_reason
        return reasons

    async def summary(self, db, preset_id, scope_id=None, provider=None, *, publication=None, work_item_id=None):
        sessions = async_sessionmaker(_summary_engine(db), expire_on_commit=False, autoflush=False)
        # The revalidation reads reset their transaction. Keep that rollback off the caller's session.
        async with sessions() as observation_db:
            if work_item_id is None:
                return await self._observe_summary(observation_db, preset_id, scope_id, provider, publication)
            fence = publication if publication is not None else _PublicationFence()
            deadline = asyncio.get_running_loop().time() + self.observation_seconds
            result = None
            try:
                async with asyncio.timeout_at(deadline):
                    for _ in range(_SCOPED_SOURCE_ATTEMPTS):
                        fence.retry_source = False
                        result = await self._observe_summary(observation_db, preset_id, scope_id, provider, fence,
                            work_item_id=work_item_id, deadline=deadline)
                        if not fence.retry_source:
                            break
            except TimeoutError:
                if result is None:
                    raise
            return result

    async def _collect_cached_summary(self, db, team, key, source):
        _, preset_id = team
        scope_id, provider = key[:2]
        fence = _PublicationFence()
        deadline = self._clock() + self.observation_seconds
        try:
            args = {"scope_id": scope_id, "provider": provider} if (scope_id, provider) != (None, None) else {}
            if len(key) == 3:
                args["work_item_id"] = key[2]
            result = await self.summary(db, preset_id, publication=fence, **args)
        except TimeoutError:
            operations_health_service.note_team_summary_failure(preset_id, source, "timeout")
            raise
        if result is None:
            return None
        timeout = next((row for row in result.coverage_reason if row.code == "observation_timeout"), None)
        if fence.native_busy:
            operations_health_service.note_team_summary_failure(preset_id, source, "busy", "native")
        elif timeout is not None:
            operations_health_service.note_team_summary_failure(preset_id, source, "timeout", timeout.source)
        problems = await self._problems(db, preset_id, scope_id, provider, deadline) if len(key) == 2 else None
        entry = _CachedSummary(result, fence, self._clock() + _SUMMARY_CACHE_SECONDS, problems)
        if _utc(result.valid_until) > datetime.now(timezone.utc):
            cache_key = (team, key)
            self._cache[cache_key] = entry
            self._cache.move_to_end(cache_key)
            if len(self._cache) > _SUMMARY_CACHE_ENTRIES:
                self._cache.popitem(last=False)
        return entry

    async def _problems(self, db, preset_id, scope_id, provider, deadline) -> ProblemReading | None:
        """In what is left of the time for one observation. None: not read. It never changes the rest of the summary."""
        try:
            async with asyncio.timeout_at(deadline), async_sessionmaker(_summary_engine(db))() as session:
                return await read_problems(session, preset_id, scope_id, provider)
        except Exception as error:  # noqa: BLE001 - for display only; its text is never logged
            logger.warning("Dependency problems unavailable for team %s: %s", preset_id, type(error).__name__)
            return None

    async def _shared_summary(self, db, preset_id, *, scope_id=None, provider=None,
                              force=False, source="team", work_item_id=None, reader: Reader | None = None):
        team = (_summary_engine(db), preset_id)
        key = (scope_id, provider) if work_item_id is None else (scope_id, provider, work_item_id)
        cache_key = (team, key)
        wait_until = self._clock() + self.observation_seconds
        while True:
            now = self._clock()
            for old_team, expires_at in tuple(self._fresh_after.items()):
                if expires_at <= now:
                    del self._fresh_after[old_team]
            entry = self._cache.get(cache_key)
            current_hold = hold_code()
            can_force = force and team not in self._fresh_after
            if (entry is not None and not can_force and entry.expires_at > now
                    and _utc(entry.result.valid_until) > datetime.now(timezone.utc)
                    and entry.result.hold_code == current_hold):
                self._cache.move_to_end(cache_key)
                if work_item_id is not None and entry.result.coverage_complete:
                    return await self._verify_cached_summary(db, preset_id, entry, work_item_id)
                return _for_reader(entry.result, entry.problems, reader)

            pending = self._flights.get(team)
            task = self._flights.try_start(team, key, lambda: self._collect_cached_summary(db, team, key, source))
            if task is not None:
                if pending is None and can_force:
                    self._fresh_after[team] = now + _SUMMARY_CACHE_SECONDS
                break
            # A different filter cannot safely use this result. Wait for the team slot without canceling its read.
            assert pending is not None  # The summary only limits overlapping reads for the same team.
            done, _ = await asyncio.wait((pending.task,), timeout=max(0, wait_until - now))
            if not done:
                operations_health_service.note_team_summary_failure(preset_id, source, "busy")
                raise TeamSummaryBusy

        observed = await asyncio.shield(task)
        if observed is None:
            return None
        result = observed.result
        current_hold = hold_code()
        if current_hold != result.hold_code:
            result = _incomplete_summary(result, "source_changed", current_hold, scoped=work_item_id is not None)
        return _for_reader(result, observed.problems, reader)

    async def _verify_cached_summary(self, db, preset_id, entry, work_item_id):
        from app.services.agent_activity_service import _team_inputs

        result = entry.result
        deadline = self._clock() + self.observation_seconds
        try:
            native = await asyncio.wait_for(_team_inputs(db, preset_id, 256), timeout=self.observation_seconds)
            snapshot = await asyncio.wait_for(self._snapshot(db, preset_id, work_item_id=work_item_id),
                                              timeout=max(0, deadline - self._clock()))
            if snapshot is None:
                return None
            current_hold = hold_code()
            change = _changed_source(entry.fence.snapshot, snapshot, work_item_id,
                                     decision_changed=current_hold != result.hold_code)
            if change is not None:
                return _incomplete_summary(result, "source_changed", current_hold, scoped=True,
                                           work_item_id=change.work_item_id)
            if {row[0]: row for row in native} != entry.fence.native:
                return _incomplete_summary(result, "source_changed", current_hold, scoped=True)
        except (TimeoutError, OSError, ValueError, OperationalError):
            return _incomplete_summary(result, "observation_failed", hold_code())
        return result

    async def _observe_summary(self, db, preset_id, scope_id, provider, publication=None, *,
                               work_item_id=None, deadline=None):
        started = datetime.now(timezone.utc)
        loop = asyncio.get_running_loop()
        if deadline is None:
            deadline = loop.time() + self.observation_seconds
        scoped = {"work_item_id": work_item_id} if work_item_id is not None else {}
        snapshot = partial(self._snapshot, db, preset_id, scope_id, provider, **scoped)
        hold = hold_code() if work_item_id is not None else None
        matcher = await self._matcher(db, preset_id, scope_id, provider)
        initial = await snapshot()
        if initial is None:
            return None
        team, scope_rows, items, total, approvals, occupied_slots = initial[:6]
        decisions_changed = False
        if work_item_id is not None and publication is not None:
            decisions = initial[:2], initial[6].decisions, hold
            if publication.initial_decisions is None:
                publication.initial_decisions = decisions
            decisions_changed = decisions != publication.initial_decisions
        scopes = [SimpleNamespace(**row._mapping) for row in scope_rows[:32]]
        attention, visible_actions, actors, observations = [], [], set(), []
        if team.backlog_milestone:
            from app.services.github_watcher_service import milestone_routes

            for scope in scopes:
                if scope_id is not None and scope.id != scope_id:
                    continue
                routes = await milestone_routes(db, scope)
                if list(routes.values()).count(team.backlog_milestone) > 1:
                    attention.append(TeamSummaryAttention(code="milestone_routing_conflict", scope_id=scope.id))
        coverage = []
        dispatch_nonces = {}
        waiting_input, native_fence, native_known = None, {}, False
        expires = [started + timedelta(seconds=_SUMMARY_VALIDITY_SECONDS)]
        # Remaining work is computed from the unfinished items alone (#1107): their coverage, their reports and a
        # stable snapshot. The human-action, native, pause and dispatch observations feed coverage_complete only, so
        # an aging coordination observation of a paused team no longer flips a finished team's remaining work.
        items_complete = total <= self.item_limit and len(items) == total
        item_expires = list(expires)
        if not items_complete:
            coverage.append(TeamSummaryCoverageReason(code="work_item_limit"))
        if len(scope_rows) > 32:
            coverage.append(TeamSummaryCoverageReason(code="scope_limit"))
        if len(approvals) > 64:
            coverage.append(TeamSummaryCoverageReason(code="approval_limit"))
        if work_item_id is None:
            hold = hold_code()

        # Reserve five seconds of the eight-second overall deadline for native evidence and mail.
        # Recheck mail near publication. Charge the native and mail phases to their shared budget,
        # without charging intervening GitHub calls to it as well.
        from app.services.mail_request_stall_service import mail_request_stall_service
        stall_deadline = min(deadline, loop.time() + mail_request_stall_service.deadline_seconds)

        async def bounded(read, limit=None):
            remaining = (deadline if limit is None else min(deadline, limit)) - loop.time()
            if remaining <= 0:
                raise TimeoutError
            return await asyncio.wait_for(read(), timeout=remaining)

        # The identity baseline is taken BEFORE the native await, inside the stall budget. A failed
        # capture stays None (untrusted): the stall view never takes a replacement baseline.
        native_baseline, native_failure = await mail_request_stall_service.capture_baseline(
            db, preset_id, stall_deadline, **scoped)
        native_states = {}
        stall_time_left = None
        source = "native"
        reading_item_id = None
        from app.services.agent_activity_service import (
            NativeObservationBusy, _team_inputs, counts_as_external_wait, observe_team,
        )

        try:
            native = await bounded(lambda: observe_team(db, preset_id, include_agent_status=False,
                persist_identities=False, max_input_rows=256, input_fence=native_fence,
                record_input_waits=False, validity_seconds=_SUMMARY_VALIDITY_SECONDS), stall_deadline)
            stall_time_left = max(0, stall_deadline - loop.time())
            native_known = all(entry.state != "unknown" for entry in native.slots)
            leased_owner_slots = {item.owner_slot_id for item in items if item.lease_token}
            for entry in native.slots:
                reason = getattr(entry, "reason", None)
                # An unlaunched slot with no leased work has no active owner to observe.
                if entry.state != "unknown" or (reason == "no_current_binding" and entry.slot_id not in leased_owner_slots):
                    continue
                native_input = native_fence.get(entry.slot_id)
                if entry.slot_id not in occupied_slots and native_input is not None and _quiet_live_member(
                    entry, native_input[3], started,
                ):
                    continue
                coverage.append(TeamSummaryCoverageReason(code="native_unknown", slot_id=entry.slot_id,
                    activity_reason=reason if reason in _ACTIVITY_REASONS else "observation_unavailable"))
            native_states = {entry.slot_id: entry.state for entry in native.slots}
            waiting_input = [TeamWaitingInput(slot_id=entry.slot_id, reason=entry.waiting_input.reason)
                for entry in native.slots if entry.waiting_input is not None]
            expires.append(_utc(native.valid_until))
            source = "dispatch"
            dispatch = await bounded(lambda: self.attention.dispatch_snapshot(db, scopes))
            if not dispatch["complete"]:
                coverage.append(TeamSummaryCoverageReason(code="dispatch_incomplete"))
            # Capture scalars before another dispatch read can refresh the ORM rows.
            dispatch_nonces = {entry.id: entry.dispatch_nonce for entry in dispatch.get("items", ())}
            for action in dispatch["actions"]:
                kind = action.get("kind")
                code = {"inspect_attempt": "attempt_stopped", "inspect_checkpoint": "recovery_decision",
                        "review_pr": "human_review"}.get(kind)
                if code and (matcher is None or matcher.visible(action["scope_id"], action.get("work_item_id"))):
                    attention.append(TeamSummaryAttention(code=code, work_item_id=action.get("work_item_id"),
                        scope_id=action["scope_id"], issue_number=action["issue_number"]))
                    if kind in {"inspect_attempt", "inspect_checkpoint"}:
                        actors.add("operator")
            source = "pauses"
            pauses = await bounded(lambda: self._pauses(db, preset_id))
            if len(pauses) > 64:
                coverage.append(TeamSummaryCoverageReason(code="pause_limit"))
            for pause in pauses[:64]:
                if matcher is not None and not matcher.visible(pause.scope_id, pause.work_item_id):
                    continue
                attention.append(TeamSummaryAttention(code="observation_pause", pause_id=pause.id,
                    work_item_id=pause.work_item_id, scope_id=pause.scope_id, issue_number=pause.issue_number,
                    observed_at=pause.paused_at, resume_deadline=pause.resume_deadline))
                actors.add("operator")
            for item in items[:self.item_limit]:
                if item.dispatch_status == "escalated" and item.escalation_reason in {
                    "owner_idle_timeout", "owner_unavailable", "prepared_owner_unavailable"}:
                    attention.append(TeamSummaryAttention(code="owner_stalled", work_item_id=item.id,
                        scope_id=item.scope_id, issue_number=item.issue_number))
            listed = GithubWorkItem.id.in_([item.id for item in items[:self.item_limit]])
            for row in await bounded(lambda: unacknowledged_plans(db, listed)):
                attention.append(TeamSummaryAttention(code="owner_stalled", reason=PLAN_UNACKNOWLEDGED,
                    recipient=row.builder[:80], work_item_id=row.id, scope_id=row.scope_id,
                    issue_number=row.issue_number))
            source = "human_actions"
            human = await bounded(lambda: self.attention.summary(db, preset_id))
            if not human["coverage_complete"]:
                coverage.append(TeamSummaryCoverageReason(code="human_actions_incomplete"))
            expires.append(_utc(human["observation_expires_at"]))
            for action in human["actions"][:64]:
                kind, state = action.get("kind"), action.get("state")
                if kind not in _KINDS or state not in _STATES:
                    if not any(entry.code == "human_action_invalid" for entry in coverage):
                        coverage.append(TeamSummaryCoverageReason(code="human_action_invalid"))
                    continue
                if matcher is None or matcher.visible(action["scope_id"], action.get("work_item_id")):
                    visible_actions.append(action)
            if len(human["actions"]) > 64:
                coverage.append(TeamSummaryCoverageReason(code="human_action_limit"))
            source = "progress"
            for item in items[:self.item_limit]:
                reading_item_id = item.id
                value = await bounded(lambda: self.read_progress(db, item.id))
                if value is None:
                    coverage.append(TeamSummaryCoverageReason(code="progress_missing", work_item_id=item.id))
                    items_complete = False
                    continue
                observations.append(value)
                expires.append(_utc(value.valid_until))
                item_expires.append(_utc(value.valid_until))
                if value.remaining_work.state == "current" and value.remaining_work.reported_at is not None:
                    expires.append(_utc(value.remaining_work.reported_at) + MAX_AGE)
                    item_expires.append(_utc(value.remaining_work.reported_at) + MAX_AGE)
                if value.next_actor in _ACTORS:
                    actors.add(value.next_actor)
            source, reading_item_id = "native", None
            native_current = {entry[0]: entry for entry in await bounded(lambda: _team_inputs(db, preset_id, 256))}
            if native_current != native_fence:
                waiting_input = None
                coverage.append(TeamSummaryCoverageReason(code="fence_changed", source="native"))
        except (TimeoutError, OSError, ValueError, OperationalError) as error:
            _log_observation_error(preset_id, source, error)
            if publication is not None and isinstance(error, NativeObservationBusy):
                publication.native_busy = True
            waiting_input = None
            coverage.append(TeamSummaryCoverageReason(
                code="observation_timeout" if isinstance(error, TimeoutError) else "observation_failed",
                source=source, work_item_id=reading_item_id))
            items_complete = False  # a failed read may have cut the item reads short
            if stall_time_left is None:
                native_failure = native_failure or mail_request_stall_service.failure_reason(error)
            if db.in_transaction():
                await db.rollback()
        # Reuse fresh scalar rows after all asynchronous reads. Never use expired ORM attributes.
        if db.in_transaction():
            await db.rollback()
        final = await snapshot()
        if final is None:
            return None
        try:
            attempt_reasons = await bounded(
                lambda: self._inspection_reasons(db, preset_id, visible_actions, dispatch_nonces))
        except (TimeoutError, OSError, ValueError, OperationalError):
            # A reason is optional. Keep the action and its usual detail if the lookup is unavailable.
            attempt_reasons = {}
            if db.in_transaction():
                await db.rollback()
        human_actions = []
        stopped_items = {(item.scope_id, item.issue_number) for item in items[:self.item_limit]
                         if item.dispatch_status in ATTENTION_STATUSES}
        for action in visible_actions:
            # Existing action data also contains private context and prose. Use a narrow allowlist.
            kind, state = action["kind"], action["state"]
            action_scope_id, issue_number = action["scope_id"], action["issue_number"]
            action_work_item_id = action.get("work_item_id")
            assessment_current = action.get("assessment_current") is True
            reason = None
            if kind == "inspect_attempt" and state in {"requested", "context_pending"} and assessment_current:
                reason = attempt_reasons.get((action_scope_id, issue_number, action_work_item_id, action.get("dispatch_epoch")))
            human_actions.append(TeamSummaryHumanAction(
                scope_id=action_scope_id, issue_number=issue_number, work_item_id=action_work_item_id,
                kind=kind, state=state, source=action.get("source") if action.get("source") in {"leader", "dispatch"}
                else "unknown", assessment_current=assessment_current,
                pull_request_number=action.get("pull_request_number"), escalation_reason=reason))
            stopped_inspection = (kind in {"inspect_attempt", "inspect_checkpoint"}
                                  and (action_scope_id, issue_number) in stopped_items)
            if state not in {"resolved", "historical"} and not stopped_inspection:
                actors.add("operator")
        early_change = _changed_source(initial, final, work_item_id,
                                       decision_changed=decisions_changed or hold_code() != hold)
        changed = early_change is not None
        now = datetime.now(timezone.utc)
        if changed:
            coverage.append(early_change)
        items_complete = items_complete and not changed and min(item_expires) > now
        current = [value for value in observations if value.remaining_work.state == "current"
            and value.remaining_work.reported_at is not None
            and -timedelta(minutes=5) <= now - _utc(value.remaining_work.reported_at) <= MAX_AGE]
        known = items_complete and len(current) == total and all(
            value.remaining_work.effort_low_minutes is not None
            and value.remaining_work.effort_high_minutes is not None
            and value.remaining_work.effort_low_minutes <= value.remaining_work.effort_high_minutes
            and value.remaining_work.confidence != "unknown" for value in current)
        confidence = min((value.remaining_work.confidence for value in current),
            key={"low": 0, "medium": 1, "high": 2}.get, default="high") if known else "unknown"
        remaining = TeamRemainingWork(state="known" if known else "unknown", unfinished_items=final[3],
            reported_items=len(current),
            effort_low_minutes=sum(value.remaining_work.effort_low_minutes for value in current) if known else None,
            effort_high_minutes=sum(value.remaining_work.effort_high_minutes for value in current) if known else None,
            confidence=confidence, reason="complete" if known else "context_changed" if changed
            else "observation_incomplete" if not items_complete else "report_unknown")
        final_team = final[0]
        supervisor_source = (
            (final_team.supervisor_binding_source or "team") if final_team.supervisor_actor_id is not None else None
        )
        supervisor = supervisor_observation(final_team, now=now, actor=SimpleNamespace(
            id=final_team.supervisor_actor_id, display_name=final_team.supervisor_display_name)
            if final_team.supervisor_actor_id is not None else None,
            quiet=await team_needs_no_supervision(db, final_team),  # unfiltered, whatever the summary's filter
            team_context_key=final_team.team_context_key)
        if supervisor["next_check_at"] is not None:
            boundary = supervisor["next_check_at"]
            if supervisor["status"] == "late":
                boundary += timedelta(seconds=supervisor["grace_seconds"])
            if boundary > now:
                expires.append(boundary)
        from app.services.github_team_idle_service import github_team_idle_service
        idle = []
        try:
            idle = await bounded(lambda: github_team_idle_service.observe(db, preset_id, now=now,
                record=False,
                coverage_complete=not coverage and min(expires) > now and waiting_input is not None and native_known,
                # The summary lists a provider refusal, but it is not a wait on someone else (#1091).
                external_wait=any(counts_as_external_wait(w.reason) for w in (waiting_input or []))
                or any(a.state not in {"resolved", "historical"} for a in human_actions)))
        except (TimeoutError, OSError, ValueError, OperationalError):
            if db.in_transaction():
                await db.rollback()
        # Unanswered explicit requests (#752): its own bounded, read-only view. It reuses the native
        # observation above and its fence; a changed context is not a stable observation. It never
        # adds a next actor and does not change team_idle.
        if changed:
            stall = UnansweredRequestView(complete=False, reason="fence_changed")
        else:
            mail_deadline = (stall_deadline if stall_time_left is None
                             else min(deadline, loop.time() + stall_time_left))
            stall = await mail_request_stall_service.observe(
                db, preset_id, now=now, native_states=native_states, native_ok=stall_time_left is not None,
                deadline=mail_deadline, native_fence=native_fence, native_baseline=native_baseline,
                native_failure=native_failure, **scoped)
        # The unfiltered call keeps its exact arguments; a filter is passed only when set (#1142).
        campaign_filter = {"scope_id": scope_id, "provider": provider} if matcher is not None else {}
        campaign = await self.campaign.summary(db, preset_id, human_actions if not changed else (), **campaign_filter)
        unreadable = []
        for item in final[2][:self.item_limit]:
            signal = required_ci_attention.signal(item, now=now)
            if signal is not None:
                unreadable.append(TeamRequiredCIUnreadable(**signal.model_dump(),
                    work_item_id=item.id, scope_id=item.scope_id, issue_number=item.issue_number))
        reminders = await github_operator_attention_service.reminder_snapshot(
            db, [SimpleNamespace(**row._mapping) for row in final[1]], now=now)

        # The guard describes the input state at publication. Earlier fences cannot certify the
        # result after the Mail, campaign and reminder reads have yielded.
        published = final
        publication_error = None
        rechecking_native = native_changed = False
        try:
            if work_item_id is None:
                published = await bounded(snapshot)
            if published is not None and stall_time_left is not None:
                rechecking_native = True
                published_native = {entry[0]: entry for entry in await bounded(lambda: _team_inputs(db, preset_id, 256))}
                native_changed = published_native != native_fence
            if work_item_id is not None:
                rechecking_native = False
                published = await bounded(snapshot)
        except (TimeoutError, OSError, ValueError, OperationalError) as error:
            _log_observation_error(preset_id, "publication/native" if rechecking_native else "publication", error)
            publication_error = error
            if db.in_transaction():
                await db.rollback()
        if published is None:
            return None
        published_hold = hold_code()
        publication_change = _changed_source(final, published, work_item_id, decision_changed=published_hold != hold)
        late_change = publication_change is not None
        if publication_change is not None:
            if early_change is None:
                coverage.append(publication_change)
            elif publication_change.work_item_id is None:
                coverage[coverage.index(early_change)] = publication_change
        if native_changed and not any(reason.code == "fence_changed" and reason.source == "native" for reason in coverage):
            coverage.append(TeamSummaryCoverageReason(code="fence_changed", source="native"))
        if publication_error is not None:
            code = "observation_timeout" if isinstance(publication_error, TimeoutError) else "observation_failed"
            if not any(reason.code == code for reason in coverage):
                coverage.append(TeamSummaryCoverageReason(code=code, source="native" if rechecking_native else None))
        native_unverified = native_changed or (publication_error is not None and rechecking_native)
        if native_unverified:
            waiting_input = None
        if late_change or (publication_error is not None and not rechecking_native):
            changed = True
            remaining = TeamRemainingWork(state="unknown", unfinished_items=published[3],
                reported_items=len(current), confidence="unknown", reason="context_changed")
        if late_change or native_changed:
            stall = UnansweredRequestView(complete=False, reason="fence_changed")
        elif publication_error is not None and (rechecking_native or stall.complete):
            # A partial result can still carry rows that depend on the native check.
            stall = UnansweredRequestView(complete=False, reason=mail_request_stall_service.failure_reason(publication_error))
        if published_hold:
            attention.insert(0, TeamSummaryAttention(code=published_hold))
            actors.add("operator")
        if not changed and not native_unverified:
            for entry in idle:
                attention.append(TeamSummaryAttention(code="team_idle", **entry))
                actors.add("leader")
        for entry in stall.items:
            attention.append(TeamSummaryAttention(code="unanswered_request", request_id=entry.request_id,
                requester=entry.requester, recipient=entry.recipient, unanswered_seconds=entry.unanswered_seconds))
        if not stall.complete:
            attention.append(TeamSummaryAttention(code="unanswered_request_incomplete",
                coverage_reason=stall.reason, omitted_count=stall.omitted_count or None))
        supervisor["unanswered_requests"] = stall

        valid_until = min(expires)
        if valid_until <= datetime.now(timezone.utc):
            coverage.append(TeamSummaryCoverageReason(code="window_expired"))
        complete = not coverage
        if publication is not None:
            if complete:
                publication.snapshot = published
                publication.native = native_fence
            # A fresh observation can settle item progress churn. It cannot erase a decision-gate change.
            publication.retry_source = (work_item_id is not None and bool(coverage) and
                all(reason.code == "source_changed" and reason.work_item_id == work_item_id for reason in coverage))
        return AgentTeamSummaryResponse(preset_id=preset_id, description=final_team.description,
            parent_issue_url=final_team.parent_issue_url, checked_at=now, valid_until=valid_until,
            coverage_complete=complete, coverage_reason=coverage, hold_code=published_hold, attention=attention,
            human_actions=human_actions,
            required_ci_unreadable=unreadable, reminder_attention=reminders["rows"],
            reminder_attention_complete=reminders["complete"], release_retries=reminders["retries"],
            supervisor_source=supervisor_source, supervisor_observation=supervisor,
            waiting_input=waiting_input if not changed else None,
            remaining_work=remaining, next_actors=[actor for actor in _ACTORS if actor in actors],
            next_actor_coverage_complete=complete and len(observations) == total, campaign=campaign)

    async def for_work_item(self, db, preset_id, work_item_id, *, force=None):
        """Observe this item's progress and requests alongside the team decision gates."""
        tracked_items = select(GithubWorkItem.id, GithubWorkItem.scope_id, GithubWorkItem.issue_number).join(
            TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id).where(
                TeamGithubScope.preset_id == preset_id)
        if (await db.execute(tracked_items.where(GithubWorkItem.id == work_item_id))).one_or_none() is None:
            return None
        if force is None:
            result = await self.summary(db, preset_id, work_item_id=work_item_id)
        else:
            result = await self._shared_summary(db, preset_id, force=force, source="work_item",
                                                work_item_id=work_item_id)
        if result is None:
            return None
        # A Leader-reported action can carry a tracked issue's identity before it carries the work item id.
        unbound = {(row.scope_id, row.issue_number) for row in (*result.human_actions, *result.attention)
                   if row.work_item_id is None and row.scope_id is not None and row.issue_number is not None}
        bindings = {}
        if unbound:
            rows = await db.execute(tracked_items.where(
                GithubWorkItem.milestone_replaced_at.is_(None),
                tuple_(GithubWorkItem.scope_id, GithubWorkItem.issue_number).in_(unbound),
            ))
            bindings = {(row.scope_id, row.issue_number): row.id for row in rows}

        def relevant(row):
            return (row.work_item_id or bindings.get((row.scope_id, row.issue_number))) in (None, work_item_id)

        # The issue-to-item binding read can wait after the observation has been published.
        current_hold = hold_code()
        if current_hold != result.hold_code:
            result = _incomplete_summary(result, "source_changed", current_hold, scoped=True)
        updates = {
            "attention": [row for row in result.attention if relevant(row)],
            "human_actions": [row for row in result.human_actions if relevant(row)],
            "required_ci_unreadable": [
                row for row in result.required_ci_unreadable if row.work_item_id == work_item_id
            ],
        }
        if _utc(result.valid_until) <= datetime.now(timezone.utc):
            coverage = list(result.coverage_reason)
            if not any(reason.code == "window_expired" for reason in coverage):
                coverage.append(TeamSummaryCoverageReason(code="window_expired"))
            updates.update(coverage_complete=False, coverage_reason=coverage,
                           next_actor_coverage_complete=False, waiting_input=None)
        return result.model_copy(update=updates)

    async def needs_you(self, db, preset_id, *, scope_id=None, provider=None, force=None,
                        reader: Reader | None = None):
        """The summary narrowed to a repository and an assigned harness (#1141, #1142).

        The work-based parts (unfinished items, remaining work, next actors, the campaign, the human actions)
        are narrowed where they are built. The lists that come from team-wide services (reminders, waiting
        members, the supervisor row, the stored attention rows) are trimmed here by the same rule. The dependency
        problems need a ``reader`` and the shared reading, so ``force`` must be set.
        """
        unfiltered = scope_id is None and provider is None
        if unfiltered:
            if force is None:
                return await self.summary(db, preset_id)
            return await self._shared_summary(db, preset_id, force=force, reader=reader)
        match = await self._matcher(db, preset_id, scope_id, provider)
        if force is None:
            result = await self.summary(db, preset_id, scope_id=scope_id, provider=provider)
        else:
            result = await self._shared_summary(db, preset_id, scope_id=scope_id, provider=provider,
                                                force=force, source="filtered", reader=reader)
        if result is None:
            return None
        visible = match.visible
        # Work reasons already use the filtered snapshot. A hidden native slot can still affect
        # team-wide completeness, so retain its fixed reason without any slot details.
        coverage = [row for row in result.coverage_reason if row.slot_id is None or visible(None, slot_id=row.slot_id)]
        if not coverage and result.coverage_reason:
            code = result.coverage_reason[0].code
            coverage = [TeamSummaryCoverageReason(code=code,
                activity_reason="observation_unavailable" if code == "native_unknown" else None)]
        update = {
            "human_actions": [row for row in result.human_actions if visible(row.scope_id, row.work_item_id)],
            "attention": [row for row in result.attention if visible(row.scope_id, row.work_item_id)],
            "required_ci_unreadable": [row for row in result.required_ci_unreadable
                                       if visible(row.scope_id, row.work_item_id)],
            "reminder_attention": [row for row in result.reminder_attention
                                   if visible(row.scope_id, row.work_item_id, row.owner_slot_id)],
            "release_retries": [row for row in result.release_retries
                                if visible(row.scope_id, row.work_item_id, row.owner_slot_id)],
            "coverage_reason": coverage,
        }
        if result.waiting_input is not None:
            update["waiting_input"] = [row for row in result.waiting_input if visible(None, slot_id=row.slot_id)]
        observation = result.supervisor_observation
        if observation is not None and observation.attention and not visible(None):
            update["supervisor_observation"] = observation.model_copy(update={"attention": None})
        return result.model_copy(update=update)


agent_team_summary_service = AgentTeamSummaryService()
