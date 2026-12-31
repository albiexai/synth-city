"""Observational factory projections: bulk SQL, bounded runtime reads, no mutations."""
from __future__ import annotations

import base64
import binascii
import dataclasses
import json
import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import get_args

from sqlalchemy import Integer, and_, case, cast, exists, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.database import (
    AgentPaneBinding, AgentTeamPreset, AgentTeamSlot, Campaign, CampaignBacklogReading, GithubPlanRefusal,
    GithubWorkItem, GithubWorkspace, MailAgentSession, MailPaneLifecycle, MailTeamMember, TeamGithubScope,
)
from app.models import factory_schemas as wire
from app.services import campaign_membership, campaign_partition
from app.services import campaign_progress_service as campaign_progress
from app.services import campaign_record_service as campaigns
from app.services import campaign_snapshot_service as campaign_snapshots
from app.services.campaign_reading_service import ReadingTarget, load_readings
from app.services.factory_audit_service import current_context_key
from app.services.factory_verifying_wait import SUMMARIES as VERIFYING_SUMMARIES
from app.services.factory_verifying_wait import explain_verifying, load_active_head_reviews, load_verifying_facts, observed_head
from app.services.agent_mail_service import MCP_HEARTBEAT_TTL_SECONDS
from app.services.agent_team_campaign_service import (
    AgentTeamCampaignService, BacklogIssue, _backlog, _parent, _repository, agent_team_campaign_service,
)
from app.services.dependency_projection import Reader, needs_attention
from app.services.github_coordination_service import hold_code
from app.services.github_dispatch_difficulty import difficulty_from_labels, tier_allows_difficulty
from app.services.github_dispatch_priority import dispatch_order_key, effective_priority
from app.services.github_dispatch_scheduler import github_dispatch_scheduler
from app.services.github_dispatch_service import (
    ESCALATION_REASONS, RESTORING_HOST_HOLDS_NOTE, _eligible_owner_condition, github_dispatch_service, reserved_work_condition,
)
from app.services.github_plan_refusal_service import current_plan_refusal_id
from app.services.github_stopped_attempt_actor import (
    StoppedAttemptStep, approved_continuation_awaits_delivery, stopped_attempt_policy, stopped_attempt_step,
)
from app.services.github_watcher_service import _blocked_admission_numbers, matches_milestone_route, milestone_routes
from app.services.github_work_item_disposition_service import disposition_condition, pending_dispatch_allowed
from app.services.github_work_item_projection import _load_work_item_authority, _work_item_response, work_item_path_comparison
from app.services.github_workspace_readiness import work_item_workspace_wait_reason
from app.services.host_levels import host_levels
from app.services.initial_path_wait import InitialPathReason, initial_path_reason
from app.services.other_factory_label_service import OTHER_FACTORY_LABEL, OTHER_FACTORY_NOTE, issues_elsewhere
from app.services.providers import get_providers
from app.services.ready_list_service import has_ready_label
from app.services.work_dependencies import WorkDependencies, load_dependencies
from app.services.work_item_states import ATTENTION_STATUSES, DONE_STATUSES, FINISHED_STATUSES


CATEGORY_STATUSES = {
    "queued": ("pending",), "active": ("dispatched", "verifying"),
    "review": ("awaiting_human_review", "ready_for_review"),
    "attention": ATTENTION_STATUSES, "finished": FINISHED_STATUSES,
}
STATUS_CATEGORY = {status: category for category, statuses in CATEGORY_STATUSES.items() for status in statuses}
# Status sort follows the displayed category, so split parents and deliberate holds (#1904)
# never sort as attention.
BOARD_STATUS_ORDER = ("attention", "review", "active", "queued", "waiting", "split", "deferred", "finished")

# Schema-v1 summaries never interpolate freeform persisted/private diagnostics.
REASON_SUMMARIES = {
    "unknown": "State needs inspection.",
    "team_paused": "Team automation is paused.", "scope_paused": "Repository intake is paused.",
    "dispatch_paused": "New dispatch is paused. Work in flight continues.",
    "recovery_only_gate": "Normal intake is blocked while recovery mode is active.",
    "scheduler_stopped": "The scheduler is stopped.",
    "runtime_not_observed": "Runtime availability has not been observed.",
    "job_not_scheduled": "Repository intake is not scheduled.",
    "intake_eligible": "Configured intake is available; work eligibility still applies.",
    "work_queued": "Waiting for dispatch.",
    # #3451: new work that the host holds. Members read these, so they name no folder and no number.
    "queued_low_disk": "A disk of the host is low on space, filling fast, or read-only. New work waits.",
    "queued_low_memory": "The host is low on memory. New work waits.",
    "queued_host_unread": "The factory reads the host after a start. New work waits until then.",
    "continuation_low_disk": "A disk of the host is low on space, filling fast, or read-only. The approved continuation waits.",
    "continuation_low_memory": "The host is low on memory. The approved continuation waits.",
    "continuation_host_unread": "The factory reads the host after a start. The approved continuation waits until then.",
    "pr_draft": "The pull request is a draft. The owner must mark it ready.",
    "pr_readiness_unavailable": "Pull request readiness could not be verified.",
    "independent_review_hold": "The pull request is held for independent review.",
    "review_hold_unavailable": "The review hold state could not be verified.",
    "independent_acceptance_required": "A current independent reviewer must accept the candidate commit.",
    "required_check_missing": "One or more configured required checks are missing on the candidate commit.",
    "required_check_unsuccessful": "One or more configured required checks still need a successful result.",
    "required_checks_inconclusive": "A required check was inconclusive and still needs a successful result.",
    "required_ci_unreadable": "Required GitHub check evidence could not be read.",
    "ci_observation_deferred": "The required check observation could not be completed. The controller will check again.",
    "initial_paths_inconclusive": "The path comparison is inconclusive. The controller will recheck. "
                                  "If it persists, the Leader should ask the Supervisor to investigate.",
    "initial_paths_out_of_scope": "The candidate changes paths outside the approved plan.",
    "merge_checks_pending": "GitHub checks or commit statuses are still pending for this merge.",
    "merge_checks_stalled": "GitHub checks exceeded the configured automatic merge wait.",
    "auto_merge_retry_pending": "The last automatic merge attempt failed temporarily. The controller will try again.",
    "auto_merge_retries_exhausted": "Automatic merge exhausted its retries. A human must review the merge failure.",
    "auto_merge_cap_reached": "The repository has reached its daily automatic merge limit.",
    "auto_merge_pending": "Waiting for the controller to evaluate automatic merge.",
    "owner_ack_required": "Waiting for the assigned owner to acknowledge the plan.",
    "work_assigned": "Work is assigned to the owner.", "human_review": "Ready for human review.",
    "abandoned_by_operator": "Operator requested stop. Retry may remain available.",
    "attempt_escalated": "The attempt is stopped in factory tracking and needs attention.",
    "approval_pending": "Waiting for the designated Leader's decision.",
    "not_escalated": "Only escalated work can be retried.",
    "active_continuation": "Resolve the active continuation before retrying.",
    "pr_preserved": "Resolve the preserved PR before retrying.",
    "retry_eligible": "The existing retry state checks permit retry.",
    "continuation_disabled": "Continuation is disabled for this repository.",
    "continuation_delivery_pending": "The approved continuation is awaiting delivery.",
    "continuation_ack_required": "The owner must acknowledge the approved continuation.",
    "continuation_not_escalated": "Recovery requires an escalated attempt.",
    "continuation_reason_not_allowed": "The existing recovery route does not permit this reason.",
    "continuation_pr_required": "Recovery requires the preserved PR.",
    "workspace_lease_required": "Recovery requires the current workspace lease.",
    "continuation_budget_exhausted": "The existing continuation budget is exhausted.",
}
REASON_SUMMARIES.update(VERIFYING_SUMMARIES)
REASON_SUMMARIES.update({reason.code: reason.summary for reason in InitialPathReason})

# These prefixes are written by the verification poll. Return only fixed summaries,
# since the remainder can contain check names, paths, or GitHub error details.
_VERIFICATION_WAIT_PREFIXES = (
    (("PR draft state could not be read", "PR readiness could not be read"), "unknown", "pr_readiness_unavailable"),
    (("Review hold labels could not be read", "Review hold label is invalid"), "unknown", "review_hold_unavailable"),
    (("Waiting for reviewer acceptance", "Reviewer requires changes at head", "Head changed since acceptance",
      "The acceptance at head"), "human", "independent_acceptance_required"),
    (("GitHub checks inconclusive:",), "unknown", "required_checks_inconclusive"),
    (("GitHub checks are unavailable",), "unknown", "required_ci_unreadable"),
    (("Required CI observation was deferred.",), "unknown", "ci_observation_deferred"),
    (("initial_paths_inconclusive:",), "controller", "initial_paths_inconclusive"),
    (("initial_paths_out_of_scope:",), "leader", "initial_paths_out_of_scope"),
    (("Auto-merge waiting for checks",), "unknown", "merge_checks_pending"),
    (("Auto-merge blocked: GitHub checks stalled",), "human", "merge_checks_stalled"),
    (("Transient merge failure",), "unknown", "auto_merge_retry_pending"),
    (("Auto-merge retry budget exhausted",), "human", "auto_merge_retries_exhausted"),
    (("Auto-merge budget exhausted",), "human", "auto_merge_cap_reached"),
)
# #1181: the dispatcher's own list, so the projection never falls behind it.
KNOWN_ESCALATIONS = ESCALATION_REASONS


class FactoryReadError(ValueError):
    def __init__(self, code: str, status: int):
        self.code, self.status = code, status
        super().__init__({"invalid_filter": "Select valid compatible filters.",
                          "invalid_cursor": "Refresh from start with the selected filters.",
                          "resource_not_found": "The selected resource was not found.",
                          "projection_failed": "Factory observations could not be loaded."}[code])


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def naive_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=None) if value.tzinfo is None else value.astimezone(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class RuntimeSnapshot:
    public: wire.RuntimeObservation
    job_ids: frozenset[str] | None


def observe_runtime() -> RuntimeSnapshot:
    """Read the same active gate as the public predicate; never ensure/start/sync."""
    try:
        mode = "recovery_only" if github_dispatch_scheduler.recovery_only_attempt is not None else "normal"
        scheduler = github_dispatch_scheduler.scheduler
        if scheduler is None:
            state, jobs = "stopped", frozenset()
        else:
            running = scheduler.running
            state = "running" if running is True else "stopped" if running is False else "unknown"
            jobs = frozenset(job.id for job in scheduler.get_jobs())
        return RuntimeSnapshot(wire.RuntimeObservation(
            mode=mode, scheduler_state=state, observed_at=utc_now(),
            reason_code="runtime_not_observed" if state == "unknown" else None,
        ), jobs)
    except Exception:
        return RuntimeSnapshot(wire.RuntimeObservation(mode="unknown", scheduler_state="unknown",
                                                      observed_at=None, reason_code="runtime_not_observed"), None)


def github_identity(scope: TeamGithubScope) -> wire.GithubIdentity:
    owner, name = scope.repo_owner, scope.repo_name
    if not (re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", owner)
            and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", name) and name not in (".", "..")):
        raise FactoryReadError("projection_failed", 500)
    return wire.GithubIdentity(owner=owner, name=name)


def encode_cursor(kind: str, filters: wire.FactoryFilters, row, rank: int | None = None) -> str:
    value = {"v": 1, "kind": kind, "filters": filters.model_dump(),
             "updated_at": row.updated_at.replace(tzinfo=timezone.utc).isoformat(), "id": row.id}
    if rank is not None:
        value["rank"] = rank
    return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":"), sort_keys=True).encode()).decode().rstrip("=")


def decode_cursor(cursor: str | None, kind: str, filters: wire.FactoryFilters):
    if cursor is None:
        return None
    try:
        if not cursor or len(cursor) > 2048:
            raise ValueError
        value = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
        ranked = isinstance(filters, wire.WorkFilters) and filters.sort != "updated"
        keys = {"v", "kind", "filters", "updated_at", "id"}
        if ranked:
            keys.add("rank")
        if (type(value) is not dict or set(value) != keys
                or type(value["v"]) is not int or value["v"] != 1 or value["kind"] != kind
                or json.dumps(value["filters"], sort_keys=True) != json.dumps(filters.model_dump(), sort_keys=True)
                or type(value["id"]) is not int
                or not 0 < value["id"] < 2**63 or not isinstance(value["updated_at"], str)):
            raise ValueError
        timestamp = datetime.fromisoformat(value["updated_at"])
        if timestamp.tzinfo is None:
            raise ValueError
        rank = value.get("rank")
        if ranked:
            low, high = (0, len(BOARD_STATUS_ORDER)) if filters.sort == "status" else (1, 10000)
            if type(rank) is not int or not low <= rank <= high:
                raise ValueError
        return naive_utc(timestamp), value["id"], rank
    except (ValueError, TypeError, KeyError, binascii.Error, OverflowError):
        raise FactoryReadError("invalid_cursor", 422) from None


async def validate_filters(db: AsyncSession, filters: wire.FactoryFilters) -> None:
    if filters.provider is not None and filters.provider not in {p.id for p in get_providers()}:
        raise FactoryReadError("invalid_filter", 422)
    scope = None
    if filters.scope_id is not None:
        scope = await db.get(TeamGithubScope, filters.scope_id)
        if scope is None:
            raise FactoryReadError("resource_not_found", 404)
        if filters.team_id is not None and scope.preset_id != filters.team_id:
            raise FactoryReadError("invalid_filter", 422)
    if filters.team_id is not None and await db.get(AgentTeamPreset, filters.team_id) is None:
        raise FactoryReadError("resource_not_found", 404)

    if isinstance(filters, wire.WorkFilters) and filters.owner_slot_id is not None:
        slot = await db.get(AgentTeamSlot, filters.owner_slot_id)
        if slot is None:
            raise FactoryReadError("resource_not_found", 404)
        if ((filters.team_id is not None and slot.preset_id != filters.team_id)
                or (scope is not None and slot.preset_id != scope.preset_id)):
            raise FactoryReadError("invalid_filter", 422)


def work_query(filters: wire.FactoryFilters):
    query = (select(GithubWorkItem, TeamGithubScope, AgentTeamPreset)
             .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
             .join(AgentTeamPreset, AgentTeamPreset.id == TeamGithubScope.preset_id)
             .outerjoin(AgentTeamSlot, and_(AgentTeamSlot.id == GithubWorkItem.owner_slot_id,
                                           AgentTeamSlot.preset_id == TeamGithubScope.preset_id)))
    if filters.team_id is not None:
        query = query.where(AgentTeamPreset.id == filters.team_id)
    if filters.scope_id is not None:
        query = query.where(TeamGithubScope.id == filters.scope_id)
    if filters.provider is not None:
        query = query.where(AgentTeamSlot.provider == filters.provider)
    if not isinstance(filters, wire.WorkFilters):
        return query
    if filters.owner_slot_id is not None:
        query = query.where(AgentTeamSlot.id == filters.owner_slot_id)
    if filters.issue_number is not None:
        query = query.where(GithubWorkItem.issue_number == filters.issue_number)
    category = filters.category
    if category == "unknown":
        query = query.where(GithubWorkItem.dispatch_status.not_in(tuple(STATUS_CATEGORY)))
    elif category == "open":
        # Every item that is not finished. Unknown future statuses stay in.
        query = query.where(GithubWorkItem.dispatch_status.not_in(CATEGORY_STATUSES["finished"]))
    elif category in {"split", "waiting", "deferred"}:
        query = query.where(disposition_condition(category))
    elif category != "all":
        query = query.where(GithubWorkItem.dispatch_status.in_(CATEGORY_STATUSES[category]), ~disposition_condition())
        if category == "finished":
            query = query.where(~disposition_condition("deferred"))
    return query


def repository_query(filters: wire.FactoryFilters):
    query = select(TeamGithubScope, AgentTeamPreset).join(AgentTeamPreset, AgentTeamPreset.id == TeamGithubScope.preset_id)
    if filters.team_id is not None:
        query = query.where(AgentTeamPreset.id == filters.team_id)
    if filters.scope_id is not None:
        query = query.where(TeamGithubScope.id == filters.scope_id)
    if filters.provider is not None:
        # A scope has no owner. Provider scope views match the team's configured
        # roster; work views still filter strictly by each item's actual owner.
        query = query.where(exists(select(AgentTeamSlot.id).where(
            AgentTeamSlot.preset_id == TeamGithubScope.preset_id, AgentTeamSlot.provider == filters.provider)))
    return query


async def counts(db: AsyncSession, query) -> wire.FactoryCounts:
    category = case(
        (disposition_condition("split"), "split"),
        (disposition_condition("waiting"), "waiting"),
        (disposition_condition("deferred"), "deferred"),
        else_=case(STATUS_CATEGORY, value=GithubWorkItem.dispatch_status, else_="unknown"),
    ).label("category")
    selected = query.with_only_columns(GithubWorkItem.id, category).subquery()
    rows = (await db.execute(select(selected.c.category, func.count()).group_by(selected.c.category))).all()
    value = dict.fromkeys(wire.FactoryCounts.model_fields, 0)
    for category, count in rows:
        value[category] += count
        value["total"] += count
    return wire.FactoryCounts(**value)


def intake(scope, team, runtime: RuntimeSnapshot) -> wire.IntakeProjection:
    if not team.autonomy_enabled:
        code, state = "team_paused", "blocked"
    elif not scope.enabled:
        code, state = "scope_paused", "blocked"
    elif runtime.public.mode == "recovery_only":
        code, state = "recovery_only_gate", "blocked"
    elif runtime.public.scheduler_state == "stopped":
        code, state = "scheduler_stopped", "blocked"
    elif runtime.public.mode == "unknown" or runtime.public.scheduler_state == "unknown" or runtime.job_ids is None:
        code, state = "runtime_not_observed", "unknown"
    elif github_dispatch_scheduler._job_id(scope.repo_owner, scope.repo_name) not in runtime.job_ids:
        code, state = "job_not_scheduled", "blocked"
    elif team.dispatch_paused:
        code, state = "dispatch_paused", "blocked"
    else:
        code, state = "intake_eligible", "eligible"
    return wire.IntakeProjection(state=state, reason_code=code, summary=REASON_SUMMARIES[code])


def poll(scope, effective_intake, now) -> wire.PollObservation:
    if effective_intake.state == "blocked" and effective_intake.reason_code != "dispatch_paused":
        freshness = "suspended"
    elif effective_intake.state == "unknown":
        freshness = "unknown"
    elif scope.last_polled_at is None:
        freshness = "never_polled"
    elif naive_utc(scope.last_polled_at) < naive_utc(now) - timedelta(seconds=2 * settings.github_dispatch_interval_seconds):
        freshness = "stale"
    else:
        freshness = "fresh"
    return wire.PollObservation(interval_seconds=settings.github_dispatch_interval_seconds,
                                last_polled_at=scope.last_polled_at, freshness=freshness)


async def repository_projections(db, rows, runtime, now):
    if not rows:
        return []
    # Bulk observation includes teams outside the selected filters. Independent
    # scopes remain separate; this is an advisory collision, not arbitration.
    collisions = (await db.execute(select(TeamGithubScope)
        .join(AgentTeamPreset, AgentTeamPreset.id == TeamGithubScope.preset_id)
        .where(TeamGithubScope.enabled.is_(True), AgentTeamPreset.autonomy_enabled.is_(True)))).scalars().all()
    by_identity = defaultdict(list)
    for candidate in collisions:
        identity = github_identity(candidate)
        ready = candidate.dispatch_label.casefold()  # GitHub has one label for both spellings
        by_identity[(identity.owner.lower(), identity.name.lower(), ready)].append(candidate.id)
    result = []
    for scope, team in rows:
        identity = github_identity(scope)
        configured = bool(team.autonomy_enabled and scope.enabled)
        ready = scope.dispatch_label.casefold()
        others = sorted(i for i in by_identity[(identity.owner.lower(), identity.name.lower(), ready)]
                        if i != scope.id) if configured else []
        effective = intake(scope, team, runtime)
        result.append(wire.RepositoryProjection(
            scope_id=scope.id, team=wire.TeamReference(id=team.id, name=team.name), github=identity,
            team_automation_enabled=team.autonomy_enabled, scope_enabled=scope.enabled,
            configured_enabled=configured, intake=effective, poll=poll(scope, effective, now),
            overlap=wire.OverlapObservation(state="warning" if others else "none", other_scope_ids=others),
        ))
    return result


async def actor_evidence(db, team_ids, authority):
    slots = (await db.execute(select(AgentTeamSlot).where(AgentTeamSlot.preset_id.in_(team_ids))
                            .order_by(AgentTeamSlot.position, AgentTeamSlot.id))).scalars().all()
    members = (await db.execute(select(MailTeamMember).where(
        MailTeamMember.team_preset_id.in_(team_ids), MailTeamMember.participant_kind == "team_slot"))).scalars().all()
    member_ids = [m.id for m in members]
    sessions = (await db.execute(select(MailAgentSession).where(MailAgentSession.member_id.in_(member_ids)))).scalars().all()
    bindings = (await db.execute(select(AgentPaneBinding).where(AgentPaneBinding.preset_id.in_(team_ids)))).scalars().all()
    retired = (await db.execute(select(MailPaneLifecycle).where(
        MailPaneLifecycle.pane_pid.in_([b.pane_pid for b in bindings])))).scalars().all()
    return slots, members, sessions, bindings, {
        (r.pane_pid, r.pane_proc_start): r.retired_at for r in retired}


def association(slot, member, sessions, bindings, retired, now):
    if slot is None or member is None:
        return wire.SessionAssociation(state="unknown")
    candidates = [s for s in sessions if s.member_id == member.id and s.source == "mcp"
                  and s.capability_token_hash is not None and s.team_preset_id == slot.preset_id
                  and s.team_slot_id == slot.id]
    if not candidates:
        return wire.SessionAssociation(state="unknown")
    live = [s for s in candidates if s.closed_at is None and s.mailbox_status == "connected"
            and naive_utc(s.last_seen_at) >= naive_utc(now) - timedelta(seconds=MCP_HEARTBEAT_TTL_SECONDS)]
    if len(live) > 1:
        return wire.SessionAssociation(state="ambiguous")
    if not live:
        # A stale heartbeat with a PID can still be live under the legacy
        # predicate. Without a process observation, retain unknown, not offline.
        offline = all(s.closed_at is not None or (s.pid is None and (
            s.mailbox_status == "offline" or naive_utc(s.last_seen_at) < naive_utc(now)
            - timedelta(seconds=MCP_HEARTBEAT_TTL_SECONDS))) for s in candidates)
        return wire.SessionAssociation(state="offline" if offline else "unknown")
    current = live[0]
    verified = [b for b in bindings if b.slot_id == slot.id and b.preset_id == slot.preset_id
                and current.bound_pane_pid == b.pane_pid and current.bound_pane_proc_start == b.pane_proc_start
                and (b.pane_pid, b.pane_proc_start) not in retired]
    if len(verified) != 1:
        return wire.SessionAssociation(state="unknown")
    return wire.SessionAssociation(state="bound", observed_provider=current.provider,
        bridge_target=wire.BridgeTarget(team_id=slot.preset_id, slot_id=slot.id,
                                       member_id=member.id, session_id=current.id))


def _verification_wait(item, legacy, *, auto_merge):
    note = item.status_note or ""
    if legacy.required_ci_unreadable is not None:
        return "unknown", "required_ci_unreadable"
    if note.startswith(f"PR #{item.pr_number} is draft."):
        return "owner", "pr_draft"
    if note.startswith(f"PR #{item.pr_number} is held for independent review."):
        return "human", "independent_review_hold"
    if note.startswith("Required GitHub checks blocked: "):
        blockers = note.removeprefix("Required GitHub checks blocked: ")
        blockers = blockers.partition(" Non-blocking GitHub check failures (")[0]
        missing = any(check.endswith(": missing") for check in blockers.split("; "))
        return "unknown", "required_check_missing" if missing else "required_check_unsuccessful"
    path_reason = initial_path_reason(note)
    if path_reason is not None:
        return path_reason.actor, path_reason.code
    for prefixes, actor, code in _VERIFICATION_WAIT_PREFIXES:
        if note.startswith(prefixes):
            return actor, code
    if item.dispatch_status == "verifying":
        # The legacy projection prepends only a current-head readiness note.
        path_reason = initial_path_reason((legacy.status_note or "").partition("\n")[0])
        if path_reason is not None:
            return path_reason.actor, path_reason.code
        return "unknown", "checks_running"
    if auto_merge and note.startswith(f"PR #{item.pr_number} is ready for review."):
        return "unknown", "auto_merge_pending"
    return "human", "human_review"


# The note-based answers of a verifying item that the stored facts replace (#2140). Holds, merge and path states keep theirs.
_REPLACED_BY_FACTS = frozenset({"checks_running", "pr_draft", "independent_acceptance_required", "required_check_missing",
                                "required_check_unsuccessful", "required_checks_inconclusive"})


_CHECK_NOTE_CODES = frozenset({"required_check_missing", "required_check_unsuccessful", "required_checks_inconclusive"})
_MISSING_EVIDENCE = frozenset({"no_head_recorded", "checks_not_observed", "no_required_checks_recorded",
                               "checks_observation_stale", "checks_incomplete", "checks_unreadable", "checks_not_reported"})


def _queued_code(item) -> str:
    """Why a pending item waits, from the reason that the dispatcher stored."""
    if item.pending_reason == "queued_low_disk":  # until the holds are restored, no disk is known to be low
        return "queued_host_unread" if item.status_note == RESTORING_HOST_HOLDS_NOTE else "queued_low_disk"
    return "queued_low_memory" if item.pending_reason == "queued_low_memory" else "work_queued"


def _continuation_host_reason() -> str | None:
    reason = github_dispatch_service._host_wait_reason(observe=False)
    if reason == "queued_low_disk":
        return "continuation_host_unread" if host_levels.holds().restoring else "continuation_low_disk"
    return "continuation_low_memory" if reason == "queued_low_memory" else None


def waiting(item, legacy, owner_session, *, stopped_step=None, display_state=None, auto_merge=False,
            continuation_host_reason=None,
            workspace_wait_counts: tuple[int, int] | None = None, verifying_facts=None, now=None,
            dependencies: wire.DependencyInfo | None = None):
    status = item.dispatch_status
    if display_state is not None:
        if display_state.kind == "split" and display_state.ready_to_end:
            return wire.WaitingActor(actor="leader", reason_code="split_ready_to_end",
                summary="All split parts have merged. The Leader can end the parent as superseded.")
        return None
    if status in FINISHED_STATUSES:
        return None
    if status in ATTENTION_STATUSES:
        if continuation_host_reason is not None:
            return wire.WaitingActor(actor="controller", reason_code=continuation_host_reason,
                                     summary=REASON_SUMMARIES[continuation_host_reason])
        actor = stopped_step.actor if stopped_step else "operator"
        if stopped_step is StoppedAttemptStep.DECIDE:
            code = "approval_pending"
        elif stopped_step is StoppedAttemptStep.ACKNOWLEDGE:
            code = "continuation_ack_required"
        elif item.escalation_reason == "abandoned_by_operator":
            code = "abandoned_by_operator"
        else:
            # Unknown persisted reasons use the fixed stopped-attempt summary (#1181).
            code = "attempt_escalated"
    elif legacy.pending_approval_status == "pending":
        actor, code = "leader", "approval_pending"
    elif status == "pending":
        if dependencies is not None and dependencies.state == "held":
            return wire.WaitingActor(actor="unknown", reason_code="dependency_hold", summary=dependencies.text)
        if item.pending_reason == OTHER_FACTORY_LABEL:
            return wire.WaitingActor(actor="human", reason_code=OTHER_FACTORY_LABEL, summary=OTHER_FACTORY_NOTE)
        if workspace_wait_counts is not None and legacy.workspace_wait_reason == "no_free_workspace":
            disabled, leased = workspace_wait_counts
            return wire.WaitingActor(
                actor="unknown",
                reason_code="queued_no_workspace",
                summary=f"No dispatch workspace is available. The pool has {disabled} disabled and {leased} leased.",
            )
        actor, code = "unknown", _queued_code(item)
    elif status in ("verifying", "ready_for_review"):
        actor, code = _verification_wait(item, legacy, auto_merge=auto_merge)
        if status == "verifying" and verifying_facts is not None and code in _REPLACED_BY_FACTS:
            explained = explain_verifying(verifying_facts, now)
            # Missing check evidence: the stored note of the poll is more specific than "no head" or "not observed".
            if not (code in _CHECK_NOTE_CODES and explained.actor == "unknown" and explained.reason_code in _MISSING_EVIDENCE):
                return explained
    elif status == "dispatched":
        actor, code = "owner", "owner_ack_required" if item.ack_received_at is None else "work_assigned"
    elif status == "awaiting_human_review":
        actor, code = "human", "human_review"
    else:
        actor, code = "unknown", "unknown"
    return wire.WaitingActor(actor=actor, reason_code=code, summary=REASON_SUMMARIES[code])


def actions(legacy, *, stopped_actor=None):
    retry_code = "retry_eligible" if legacy.retry_allowed else legacy.retry_block_code
    retry_reason = ("This work was split into separate issues." if retry_code == "work_item_split"
                    else REASON_SUMMARIES.get(retry_code))
    result = [wire.FactoryAction(name="retry", state="eligible" if legacy.retry_allowed else "blocked" if retry_reason else "unknown",
        block_code=None if legacy.retry_allowed else retry_code if retry_reason else "unknown",
        reason=retry_reason or REASON_SUMMARIES["unknown"], required_actor=stopped_actor or "leader")]
    # Prepared-attempt resume is a different remedy from continuation proposal.
    # Do not relabel continuation policy as that route's eligibility predicate.
    result.append(wire.FactoryAction(name="resume_attempt", state="unknown", block_code="unknown",
        reason="Open attempt recovery to check available actions.", required_actor="operator"))
    for name, actor in (("escalate_attempt", "operator"), ("cancel_continuation_request", "owner"),
                        ("cancel_active_revision", "operator"), ("release_recovery_checkpoint", "operator")):
        result.append(wire.FactoryAction(name=name, state="unknown", block_code="unknown",
            reason="Open attempt recovery to check available actions.", required_actor=actor))
    return result


async def _owner_queue_positions(db, slot_ids):
    slot_ids = {slot_id for slot_id in slot_ids if slot_id is not None}
    if not slot_ids:
        return {}
    item = GithubWorkItem
    queued = (await db.execute(
        select(item.id, item.scope_id, item.owner_slot_id, item.issue_number, item.dispatch_priority)
        .join(TeamGithubScope, TeamGithubScope.id == item.scope_id)
        .join(AgentTeamSlot, and_(AgentTeamSlot.id == item.owner_slot_id,
                                  AgentTeamSlot.preset_id == TeamGithubScope.preset_id))
        .where(item.dispatch_status == "pending", item.owner_slot_id.in_(slot_ids),
               pending_dispatch_allowed())
    )).all()
    by_scope_owner = defaultdict(list)
    for row in queued:
        by_scope_owner[(row.scope_id, row.owner_slot_id)].append(row)
    return {row.id: (row.scope_id, position) for queue in by_scope_owner.values()
            for position, row in enumerate(sorted(queue, key=dispatch_order_key), 1)}


async def _workspace_wait_counts(db: AsyncSession, scope_ids: set[int]) -> dict[int, tuple[int, int]]:
    if not scope_ids:
        return {}
    workspace = GithubWorkspace
    available = func.count(case((
        workspace.enabled.is_(True) & workspace.leased_item_id.is_(None), 1,
    )))
    rows = await db.execute(
        select(
            workspace.scope_id,
            func.count(case((workspace.enabled.is_(False) & workspace.leased_item_id.is_(None), 1))),
            func.count(workspace.leased_item_id),
        )
        .where(
            workspace.scope_id.in_(scope_ids),
            workspace.kind != "primary",
            workspace.dispatchable.is_(True),
        )
        .group_by(workspace.scope_id)
        .having(available == 0)
    )
    return {scope_id: (disabled, leased) for scope_id, disabled, leased in rows}


async def work_projections(db, rows, now, owner_positions=None, dependencies: WorkDependencies | None = None):
    from app.services.agent_status_service import agent_status_service
    if not rows:
        return []
    if owner_positions is None:
        owner_positions = await _owner_queue_positions(db, {item.owner_slot_id for item, _, _ in rows
                                                           if item.dispatch_status == "pending"})
    authority = await _load_work_item_authority(db, [item for item, _, _ in rows])
    team_ids = {team.id for _, _, team in rows}
    slots, members, sessions, bindings, retired = await actor_evidence(db, team_ids, authority)
    display_statuses = await agent_status_service.for_snapshot(
        db, members, slots, sessions, bindings, retired, now=now)
    slots_by_id = {s.id: s for s in slots}
    members_by_id = {m.id: m for m in members}
    members_by_slot = defaultdict(list)
    leaders = {
        team.id: slots_by_id.get(team.leader_slot_id)
        for team_id, team in {team.id: team for _, _, team in rows}.items()
    }
    leaders = {
        team_id: slot if slot is not None and slot.preset_id == team_id and slot.enabled else None
        for team_id, slot in leaders.items()
    }
    for member in members:
        slot = slots_by_id.get(member.team_slot_id)
        if slot is not None and slot.preset_id == member.team_preset_id:
            members_by_slot[slot.id].append(member)
    bindings_by_item = {
        item_id: (workspace, refusal)
        for item_id, workspace, refusal in await db.execute(
            select(GithubWorkItem.id, GithubWorkspace, GithubPlanRefusal)
            .select_from(GithubWorkItem)
            .outerjoin(GithubWorkspace, GithubWorkspace.leased_item_id == GithubWorkItem.id)
            .outerjoin(GithubPlanRefusal, GithubPlanRefusal.id == current_plan_refusal_id())
            .where(GithubWorkItem.id.in_([item.id for item, _, _ in rows]))
        )
    }
    providers = {p.id: p.display_name for p in get_providers()}
    result = []
    hold, recovery_attempt = stopped_attempt_policy(hold_code())
    workspace_wait_scopes = {
        scope.id: (scope, team) for item, scope, team in rows
        if hold is None and authority[item.id].display_state is None
        and work_item_workspace_wait_reason(item) == "no_free_workspace"
    }
    workspace_waits = {}
    if workspace_wait_scopes:
        runtime = observe_runtime()
        workspace_waits = await _workspace_wait_counts(db, {
            scope_id for scope_id, (scope, team) in workspace_wait_scopes.items()
            if intake(scope, team, runtime).state == "eligible"
        })
    routing_time = naive_utc(utc_now())
    continuation_waits = {
        item.id for item, scope, _ in rows
        if scope.continuation_enabled and authority[item.id].display_state is None
        and approved_continuation_awaits_delivery(
            item, authority[item.id].pending_approval, authority[item.id].approved_continuation, hold, now=routing_time)
    }
    continuation_host_reason = _continuation_host_reason() if continuation_waits else None
    observed_heads = {item.id: observed_head(item) for item, _, _ in rows}
    head_reviews = await load_active_head_reviews(db, [
        item.id for item, _, _ in rows
        if item.dispatch_status == "verifying" or (
            item.pr_number is not None and item.dispatch_nonce and observed_heads[item.id]
            and item.attempt_phase != "diagnostic"
        )
    ])
    verifying_facts = await load_verifying_facts(db, rows, routing_time, head_reviews=head_reviews)
    for item, scope, team in rows:
        auth = authority[item.id]
        workspace, refusal = bindings_by_item.get(item.id, (None, None))
        legacy = _work_item_response(item, scope, workspace.path if workspace else None,
            active_revision=auth.active_revision, pending_approval=auth.pending_approval,
            pending_revision=auth.pending_revision, continuation_revision_count=auth.revision_count,
            display_state=auth.display_state,
            continuation_failed_head_count=auth.failed_head_count)
        stopped_step = stopped_attempt_step(
            item, auth.pending_approval, auth.pending_revision or auth.approved_continuation or auth.active_revision, hold, recovery_attempt,
            now=routing_time)
        slot = slots_by_id.get(item.owner_slot_id)
        if slot is not None and slot.preset_id != team.id:
            slot = None
        owner_members = members_by_slot.get(slot.id, []) if slot is not None else []
        member = owner_members[0] if len(owner_members) == 1 else None
        leader_slot = leaders.get(team.id)
        leader_members = members_by_slot.get(leader_slot.id, []) if leader_slot else []
        leader_member = leader_members[0] if len(leader_members) == 1 else None
        designated_id = auth.pending_approval.leader_member_id if auth.pending_approval else item.ack_approver_member_id
        if designated_id is not None:
            designated = members_by_id.get(designated_id)
            designated_slot = slots_by_id.get(designated.team_slot_id) if designated else None
            if (designated is None or designated.team_preset_id != team.id
                    or designated_slot is None or designated_slot.preset_id != team.id):
                leader_member, leader_slot = None, None
            else:
                leader_member = designated
                leader_slot = designated_slot
        owner_session = association(slot, member, sessions, bindings, retired, now)
        if len(owner_members) > 1:
            owner_session = wire.SessionAssociation(state="ambiguous")
        leader_session = association(leader_slot, leader_member, sessions, bindings, retired, now)
        owner_session.agent_status = display_statuses.get(member.id) if member else None
        leader_session.agent_status = display_statuses.get(leader_member.id) if leader_member else None
        offline_slot = (slot if owner_session.state == "offline" else
                        leader_slot if leader_session.state == "offline" else None)
        safe = {name: getattr(legacy, name) for name in wire.SafeWorkItem.model_fields
                if name not in ("plan_refusal", "dispatch_priority")}
        safe["dispatch_priority"] = effective_priority(item.dispatch_priority)
        if refusal is not None:
            safe["plan_refusal"] = wire.PlanRefusal(
                code=refusal.code, estimate_minutes=refusal.estimate_minutes,
                limit_minutes=refusal.limit_minutes, split_suggestion=refusal.split_suggestion,
            )
        if (item.pr_number is None or item.attempt_phase == "diagnostic"
                or not re.fullmatch(r"[0-9a-fA-F]{40}", item.last_verified_sha or "")):
            safe["last_verified_sha"] = None
        queue_order = owner_positions.get(item.id)
        identity = github_identity(scope)
        depends = dependencies.of_item(item) if dependencies else None
        review_facts = []
        head = observed_heads[item.id]
        if head and item.attempt_phase != "diagnostic":
            for review in head_reviews.get(item.id, ()):
                if (review.dispatch_nonce, review.pr_number, review.head_sha) != (item.dispatch_nonce, item.pr_number, head):
                    continue
                reviewer = members_by_id.get(review.reviewer_member_id)
                review_facts.append(wire.WorkHeadReview(
                    review_kind=review.review_kind, verdict=review.verdict, reviewer_member_id=review.reviewer_member_id,
                    reviewer_name=reviewer.display_name if reviewer and reviewer.team_preset_id == team.id else None,
                ))
        result.append(wire.WorkProjection(
            item=wire.SafeWorkItem(**safe), team=wire.TeamReference(id=team.id, name=team.name),
            repository=wire.WorkRepository(scope_id=scope.id, github=identity,
                                            display_name=f"{identity.owner}/{identity.name}"),
            category=auth.display_state.kind if auth.display_state else STATUS_CATEGORY.get(item.dispatch_status, "unknown"),
            display_state=auth.display_state,
            owner_queue_position=queue_order[1] if queue_order else None,
            owner=wire.OwnerReference(slot_id=slot.id, member_id=member.id if member else None,
                name=slot.display_name, configured_provider=slot.provider, provider_label=providers.get(slot.provider)) if slot else None,
            approver=wire.ApproverReference(slot_id=leader_slot.id, member_id=leader_member.id if leader_member else None,
                source="explicit_assignment" if team.leader_slot_id == leader_slot.id else "unknown") if leader_slot else None,
            waiting=waiting(item, legacy, owner_session, stopped_step=stopped_step, display_state=auth.display_state,
                            auto_merge=scope.merge_policy == "auto",
                            continuation_host_reason=continuation_host_reason if item.id in continuation_waits else None,
                            workspace_wait_counts=workspace_waits.get(scope.id),
                            verifying_facts=dataclasses.replace(verifying_facts[item.id], owner_name=slot.display_name if slot else None)
                            if item.id in verifying_facts else None, now=routing_time, dependencies=depends),
            dependencies=depends,
            review_facts=review_facts,
            session=owner_session, approver_session=leader_session,
            policy=wire.WorkPolicy(merge_policy=scope.merge_policy, max_verification_retries=scope.max_verification_retries,
                                  max_approval_rounds=scope.max_approval_rounds, continuation_enabled=scope.continuation_enabled),
            workspace=wire.WorkspaceAssociation(id=workspace.id, state="leased") if workspace else None,
            actions=actions(legacy, stopped_actor=stopped_step.actor if stopped_step else None), links=wire.LinkHints(
                mail=wire.MailHint(team_id=team.id, slot_id=slot.id, member_id=member.id) if slot and member else None,
                launch_plan=wire.LaunchPlanHint(team_id=team.id, slot_id=offline_slot.id) if offline_slot else None,
                bridge_target=owner_session.bridge_target),
        ))
    return result


async def overview(db, filters):
    await validate_filters(db, filters)
    runtime, now = observe_runtime(), utc_now()
    selected_counts = await counts(db, work_query(filters))
    scopes = (await db.execute(repository_query(filters))).all()
    automation = {name: 0 for name in wire.AutomationSummary.model_fields if name != "runtime"}
    for scope, team in scopes:
        automation["configured_scopes"] += 1
        # One intake definition for every scope, as the repositories view shows it: a paused scope or team is
        # intake blocked (#1104).
        effective = intake(scope, team, runtime)
        field = {"eligible": "intake_eligible_scopes", "blocked": "intake_blocked_scopes", "unknown": "intake_unknown_scopes"}[effective.state]
        automation[field] += 1
        if not (scope.enabled and team.autonomy_enabled):
            automation["paused_scopes"] += 1
            continue
        automation["enabled_scopes"] += 1
        if effective.state == "eligible":
            freshness = poll(scope, effective, now).freshness
            automation["never_polled_scopes"] += freshness == "never_polled"
            automation["stale_scopes"] += freshness == "stale"
    from app.services.github_operator_attention_service import github_operator_attention_service
    reminders = await github_operator_attention_service.reminder_snapshot(
        db, [scope for scope, team in scopes], provider=filters.provider, now=now)
    return wire.OverviewResponse(generated_at=now, filters=filters, counts=selected_counts,
        automation=wire.AutomationSummary(runtime=runtime.public, **automation),
        reminder_attention=reminders["rows"], reminder_attention_complete=reminders["complete"],
        release_retries=reminders["retries"])


def _board_rank(sort: str):
    if sort == "status":
        rank = BOARD_STATUS_ORDER.index
        return case(
            (disposition_condition("split"), rank("split")),
            (disposition_condition("waiting"), rank("waiting")),
            (disposition_condition("deferred"), rank("deferred")),
            *((GithubWorkItem.dispatch_status.in_(CATEGORY_STATUSES[c]), rank(c))
              for c in BOARD_STATUS_ORDER if c in CATEGORY_STATUSES),
            else_=len(BOARD_STATUS_ORDER))
    if sort == "priority":
        p = GithubWorkItem.dispatch_priority
        # SQLite can store non-integral values even in an INTEGER column.
        return case((and_(p.between(1, 9999), p == cast(p, Integer)), p), else_=10000)
    return None


async def work_list(db, filters, limit, cursor, team_ids: frozenset[int] | None = None, reader: Reader | None = None):
    """Without a ``reader`` the answer says nothing about dependencies."""
    await validate_filters(db, filters)
    dependencies = await load_dependencies(db, reader) if reader is not None else None
    query = work_query(filters)
    if team_ids is not None:  # a Supervisor's read (S3c): only its teams, before counts and pagination
        query = query.where(AgentTeamPreset.id.in_(sorted(team_ids)))
    campaign = None
    if filters.campaign_id is not None:
        team_id, selected, campaign, ended, finished = await _campaign_work_scope(db, filters, team_ids, dependencies)
        if finished:  # it shows the state at its end, and the decisions are those of today
            dependencies = None
        repository = func.lower(TeamGithubScope.repo_owner + "/" + TeamGithubScope.repo_name)
        query = query.where(AgentTeamPreset.id == team_id,
                            tuple_(repository, GithubWorkItem.issue_number).in_(sorted(selected)))
        query = _current_rows(query, ended)  # one row for each issue: history is in "All time"
    if filters.dependency:
        query = query.where(GithubWorkItem.id.in_(await _attention_items(db, query, dependencies)))
    kind, owner_positions = "work", None
    cursor_rank = None
    if filters.owner_slot_id is not None and filters.category == "queued" and filters.sort == "updated":
        owner_positions = await _owner_queue_positions(db, [filters.owner_slot_id])
        selected_ids = (await db.scalars(query.with_only_columns(GithubWorkItem.id))).all()
        # A held item has no position. It stays in the list, after the others.
        visible = sorted(selected_ids, key=lambda item_id: (
            item_id not in owner_positions, owner_positions.get(item_id), item_id))
        # A cursor cannot cross a changed queue, even if its last item still exists.
        ordered = [(item_id, owner_positions.get(item_id)) for item_id in visible]
        kind = f"owner-queue:{sha256(repr(ordered).encode()).hexdigest()}"
        after = decode_cursor(cursor, kind, filters)
        if after and after[1] not in visible:
            raise FactoryReadError("invalid_cursor", 422)
        start = visible.index(after[1]) + 1 if after else 0
        page_ids = visible[start:start + limit + 1]
        rows = []
        if page_ids:
            rows = (await db.execute(query.where(GithubWorkItem.id.in_(page_ids)))).all()
            rows.sort(key=lambda row: visible.index(row[0].id))
        selected_counts = wire.FactoryCounts(total=len(visible), queued=len(visible))
    else:
        after = decode_cursor(cursor, kind, filters)
        selected_counts = await counts(db, query)
        rank = _board_rank(filters.sort)
        if after:
            timestamp, row_id, last_rank = after
            later = or_(GithubWorkItem.updated_at < timestamp,
                        and_(GithubWorkItem.updated_at == timestamp, GithubWorkItem.id < row_id))
            if rank is not None:
                later = or_(rank > last_rank, and_(rank == last_rank, later))
            query = query.where(later)
        if rank is not None:
            query = query.add_columns(rank).order_by(rank)
        rows = (await db.execute(query.order_by(
            GithubWorkItem.updated_at.desc(), GithubWorkItem.id.desc()).limit(limit + 1))).all()
        if rank is not None:
            if len(rows) > limit:
                cursor_rank = rows[limit - 1][-1]
            rows = [r[:3] for r in rows]
    has_more, rows = len(rows) > limit, rows[:limit]
    now = utc_now()
    return wire.WorkListResponse(generated_at=now, filters=filters, total=selected_counts.total,
        has_more=has_more, next_cursor=encode_cursor(kind, filters, rows[-1][0], cursor_rank) if has_more else None,
        counts=selected_counts, items=await work_projections(db, rows, now, owner_positions, dependencies),
        campaign=campaign)


async def dependency_items(db, query):
    """The items of ``query`` that can have an answer from ``WorkDependencies``, with the columns that it reads."""
    item = GithubWorkItem
    return (await db.execute(query.where(
        item.dispatch_status.not_in(FINISHED_STATUSES),
        or_(item.dependency_hold.is_not(None), item.first_brief_at.is_not(None)),
    ).with_only_columns(item.id, item.scope_id, item.issue_number, item.dispatch_status, item.milestone_replaced_at,
                        item.first_brief_at, item.dependency_hold))).all()


async def _attention_items(db, query, dependencies: WorkDependencies | None) -> list[int]:
    """The items of ``query`` that need attention, by the answer for its reader. Nothing without ``dependencies``."""
    if dependencies is None:
        return []
    return [row.id for row in await dependency_items(db, query) if needs_attention(dependencies.of_item(row))]


async def _campaign_work_scope(db, filters: wire.WorkFilters, team_ids: frozenset[int] | None,
                               dependencies: WorkDependencies | None):
    campaign = await db.get(Campaign, filters.campaign_id)
    if (campaign is None or (team_ids is not None and campaign.preset_id not in team_ids)
            or await current_context_key(db, "team", campaign.preset_id) != campaign.team_context_key):
        raise FactoryReadError("resource_not_found", 404)
    scope = await db.get(TeamGithubScope, filters.scope_id) if filters.scope_id is not None else None
    owner = await db.get(AgentTeamSlot, filters.owner_slot_id) if filters.owner_slot_id is not None else None
    team = campaign.preset_id
    if ((filters.team_id is not None and filters.team_id != team) or (scope is not None and scope.preset_id != team)
            or (owner is not None and owner.preset_id != team)):
        raise FactoryReadError("invalid_filter", 422)

    scopes = (await db.scalars(
        repository_query(wire.FactoryFilters(team_id=team, scope_id=filters.scope_id))
        .order_by(TeamGithubScope.id)
    )).all()
    view = await campaign_view(db, filters, campaign, scopes, dependencies)
    return team, view.selected, view.campaign, campaign.finished_at, campaign.status == "finished"


@dataclass(frozen=True)
class CampaignView:
    selected: set[campaign_progress.IssueKey]  # the issues whose work rows the Work page lists
    campaign: wire.WorkCampaign
    issues: Mapping[campaign_progress.IssueKey, BacklogIssue]  # from the stored readings, without those that left
    groups: Mapping[campaign_progress.IssueKey, str]
    elsewhere: frozenset[campaign_progress.IssueKey] = frozenset()  # with another factory (#2901)


async def campaign_view(db, filters: wire.WorkFilters, campaign: Campaign, scopes,
                        dependencies: WorkDependencies | None = None) -> CampaignView:
    """The members of a campaign and their groups, for the Work page and the chain (#2713)."""
    view = None
    if campaign.status != "finished":
        view = await _open_campaign_view(db, filters, campaign, scopes, dependencies)
    if view is None:  # finished, before this read or during it
        await db.refresh(campaign)
        view = await _finished_campaign_view(db, filters, campaign, scopes)
    return view


def _current_rows(query, until):
    """The current work rows. For a finished campaign: the rows that were current at its end."""
    replaced = GithubWorkItem.milestone_replaced_at
    if until is None:
        return query.where(replaced.is_(None))
    return query.where(GithubWorkItem.created_at <= until, or_(replaced.is_(None), replaced > until))


@dataclass(frozen=True)
class _CampaignRow:
    issue: campaign_progress.IssueKey
    dispatch_status: str
    attention_disposition: str | None
    milestone_replaced_at: None = None  # _campaign_rows reads only rows that count as current


async def _campaign_rows(db, filters: wire.WorkFilters, team: int, until) -> list[_CampaignRow]:
    owned = work_query(wire.FactoryFilters(team_id=team, scope_id=filters.scope_id, provider=filters.provider))
    rows = await db.execute(_current_rows(owned, until).with_only_columns(
        TeamGithubScope.repo_owner, TeamGithubScope.repo_name, GithubWorkItem.issue_number,
        GithubWorkItem.dispatch_status, GithubWorkItem.attention_disposition))
    return [_CampaignRow((f"{owner}/{name}".lower(), number), status, mark)
            for owner, name, number, status, mark in rows]


def _partition(filters, issues, rows, recorded, done_work, unplaced, *, elsewhere):
    if filters.provider is not None:  # only the issues that this harness holds
        held = {row.issue for row in rows}
        issues = {key: issue for key, issue in issues.items() if key in held}
    return campaign_partition.partition(
        issues, [(row.issue, row) for row in rows], recorded.keys() | done_work.keys(), unplaced_delivery=unplaced,
        elsewhere=elsewhere)


def _selected(filters, grouped, others):
    """The issues whose work rows the list shows."""
    closed = grouped.closed_without_delivery if filters.category == "finished" else frozenset()
    return set(grouped.groups) | grouped.elsewhere | closed | others


def _lists_not_started(filters):
    return filters.category in ("all", "open") and filters.owner_slot_id is None and filters.provider is None


async def _open_campaign_view(db, filters: wire.WorkFilters, campaign: Campaign, scopes, dependencies):
    """The numbers of the team's summary, and the issues behind them. None: the campaign finished meanwhile."""
    team = campaign.preset_id
    backlogs = {scope.id: await agent_team_campaign_service.campaign_backlog(db, campaign, scope.id)
                for scope in scopes}
    summary = await agent_team_campaign_service.summary(
        db, team, scope_id=filters.scope_id, provider=filters.provider)
    await db.refresh(campaign)
    if campaign.status == "finished":
        return None

    repositories = {_repository(scope): scope for scope in reversed(scopes)}
    read = {_repository(scope) for scope in scopes if backlogs[scope.id] is not None}
    known = {key: issue for backlog in backlogs.values() if backlog is not None for key, issue in backlog.items()}
    rows = await _campaign_rows(db, filters, team, None)
    evidence = await campaign_progress.delivery_evidence(db, campaign.team_context_key, known, repositories.keys())
    elsewhere = await issues_elsewhere(db, team, {key: issue.labels for key, issue in known.items()})
    grouped = _partition(filters, known, rows, *evidence, elsewhere=elsewhere)
    others = set()  # an unread repository: every row of an issue that did not leave
    if repositories.keys() - read:
        left = campaign_membership.latest_departures(
            await campaigns.departures(db, campaign), campaign_progress.naive_utc(utc_now()))
        parent = _parent((await db.get(AgentTeamPreset, team)).parent_issue_url)
        others = {row.issue for row in rows if row.issue[0] not in read} - left.keys()
        if parent:
            others.discard((f"{parent[0]}/{parent[1]}".lower(), parent[2]))
    not_started = None
    if read and _lists_not_started(filters):
        not_started = await _not_started_issues(db, filters, team, repositories, known, grouped.groups, dependencies)
    return CampaignView(_selected(filters, grouped, others), wire.WorkCampaign(
        id=campaign.id, selector=campaign.selector, in_scope=summary.in_scope_count, done=summary.done_count,
        not_started=not_started, counts=summary.counts, note=summary.backlog_note,
        repositories=summary.backlog_repositories, uncertain_closed_count=summary.uncertain_closed_count,
        observed_at=summary.backlog_observed_at), known, grouped.groups, grouped.elsewhere)


async def _campaign_readings(db, campaign: Campaign, scopes):
    """The campaign's own stored reading of each scope, asked for with the selection that is stored with it."""
    stored = await db.execute(select(CampaignBacklogReading.scope_id, CampaignBacklogReading.target)
                              .where(CampaignBacklogReading.campaign_key == campaign.id))
    identities = {scope_id: json.loads(target) for scope_id, target in stored}
    targets = [ReadingTarget(
        scope.id, campaign.id, scope.repo_owner, scope.repo_name, identities[scope.id]["selector"],
        tuple(identities[scope.id]["parent"]) if identities[scope.id]["parent"] else None,
    ) for scope in scopes if scope.id in identities]
    return {scope_id: reading for (scope_id, _), reading in (await load_readings(db, targets)).items()}


async def _finished_campaign_view(db, filters: wire.WorkFilters, campaign: Campaign, scopes):
    """A finished campaign, from stored facts up to its end: its readings, else its finish result, else no total."""
    team, end = campaign.preset_id, campaign.finished_at
    if end is not None:  # a repository that joined later was not part of the campaign
        scopes = [scope for scope in scopes if scope.created_at <= end]
    repositories = {_repository(scope): scope for scope in reversed(scopes)}
    rows = await _campaign_rows(db, filters, team, end)
    held = {row.issue for row in rows}
    departures = await campaigns.departures(db, campaign)
    recorded, done_work, unplaced = await campaign_progress.delivery_evidence(
        db, campaign.team_context_key, held, repositories.keys(), until=end)
    delivered = {issue for issue, at in (*recorded.items(), *done_work.items())
                 if issue in held and at >= campaign.started_at}
    period = delivered | (held & {(entry.repo.lower(), entry.issue_number) for entry in departures})

    attempts = await _campaign_readings(db, campaign, scopes)
    read = [scope for scope in scopes if scope.id in attempts and attempts[scope.id].issues is not None]
    if not read:
        values = await _finish_result(db, filters, campaign, scopes) or {"in_scope": None}
        if values["in_scope"] is None:  # an unknown total always has a reason
            values["note"] = "not_recorded"
        values.setdefault("done", len(delivered))
        return CampaignView(period, wire.WorkCampaign(id=campaign.id, selector=campaign.selector, **values), {}, {})

    # The shared rule for issues that left, with the campaign's end as its clock.
    until_end = AgentTeamCampaignService(wall_clock=(lambda: end.replace(tzinfo=timezone.utc)) if end else None)
    left = await until_end._departed(db, campaign, read, attempts)
    known = {key: issue for key, issue in _backlog(read, attempts).items() if key not in left}
    evidence = await campaign_progress.delivery_evidence(
        db, campaign.team_context_key, known, repositories.keys(), until=end)
    # A row that was delivered after the end was still under way at the end.
    later = await campaign_progress.delivery_evidence(db, campaign.team_context_key, known, repositories.keys())
    late = (later[0].keys() | later[1].keys()) - (evidence[0].keys() | evidence[1].keys())
    rows = [dataclasses.replace(row, dispatch_status="dispatched")
            if row.issue in late and row.dispatch_status in DONE_STATUSES else row for row in rows]
    elsewhere = await issues_elsewhere(db, team, {key: issue.labels for key, issue in known.items()})
    grouped = _partition(filters, known, rows, *evidence, elsewhere=elsewhere)

    read_repositories = {_repository(scope) for scope in read}
    others = {issue for issue in period if issue[0] not in read_repositories}
    members = Counter(grouped.groups.values())
    # Finish named each repository. One that left the team since took its reading with it.
    finish = None if filters.scope_id is not None else await campaign_snapshots._first(db, campaign.id)
    named = {entry["repo"].lower() for entry in finish.payload.get("repositories", [])} if finish else set()
    complete = len(read) == len(scopes) and named <= read_repositories
    outcomes = {reading.outcome for reading in attempts.values()}
    note = next((outcome for outcome in ("not_found", "too_large") if outcome in outcomes),
                None if complete else "partial")
    states = []
    for scope in scopes:
        reading = attempts.get(scope.id)
        outcome = reading.outcome if reading and reading.outcome in ("not_found", "too_large") else (
            "read" if scope in read else "unread")
        states.append(wire.CampaignBacklogRepository(
            scope_id=scope.id, repository=f"{scope.repo_owner}/{scope.repo_name}", state=outcome,
            missing=reading.missing if reading else None, observed_at=reading.observed_at if reading else None))
    not_started = None
    if _lists_not_started(filters):
        not_started = await _not_started_issues(db, filters, team, repositories, known, grouped.groups)
    return CampaignView(_selected(filters, grouped, others), wire.WorkCampaign(
        id=campaign.id, selector=campaign.selector, in_scope=grouped.total if complete else None,
        done=members["done"] + len(delivered & others), not_started=not_started,
        counts=wire.CampaignCounts(total=grouped.total, with_another_factory=len(grouped.elsewhere), **{
            group: members[group] for group in get_args(campaign_partition.Group)}),
        note=note, repositories=states, uncertain_closed_count=len(grouped.uncertain),
        observed_at=min(attempts[scope.id].observed_at for scope in read)), known, grouped.groups, grouped.elsewhere)


async def _finish_result(db, filters: wire.WorkFilters, campaign: Campaign, scopes) -> dict | None:
    """The counts that Finish stored, for a campaign without a reading. None: it stored none."""
    stored = await campaign_snapshots.latest(db, campaign.id)
    if stored is None:
        return None
    result = campaign_snapshots.Snapshot.model_validate(stored.payload)
    samples = {sample.name: sample for sample in result.metrics}
    total, merged = samples.get("issues_in_scope"), samples.get("merged")
    if filters.scope_id is not None:
        chosen = {_repository(scope) for scope in scopes}
        entry = next((entry for entry in result.repositories if entry.repo.lower() in chosen), None)
        total, merged = (entry.issue_count, entry.merged) if entry else (None, None)
    if filters.provider is not None:  # the result does not divide by harness
        total = merged = None
    values = {"in_scope": None if total is None or total.value is None else int(total.value),
              "observed_at": result.as_of}
    if merged is not None and merged.value is not None:
        values["done"] = int(merged.value)
    return values


async def _not_started_issues(
    db: AsyncSession, filters: wire.WorkFilters, team: int,
    repositories: dict[str, TeamGithubScope], backlog: dict[campaign_progress.IssueKey, BacklogIssue],
    groups: Mapping[campaign_progress.IssueKey, str], dependencies: WorkDependencies | None = None,
) -> list[wire.WorkNotStartedIssue]:
    listed = defaultdict(list)
    for repo, number in sorted(key for key, group in groups.items() if group == "not_started"):
        if filters.issue_number in (None, number):
            listed[repo].append((number, backlog[repo, number]))
    if not listed:
        return []

    builders = (await db.scalars(select(AgentTeamSlot).where(
        AgentTeamSlot.preset_id == team, AgentTeamSlot.enabled.is_(True), _eligible_owner_condition(team)))).all()
    slot_ids = [slot.id for slot in builders]
    reserved = await db.execute(select(
        GithubWorkItem.owner_slot_id, GithubWorkItem.handoff_target_slot_id, GithubWorkItem.handoff_state,
    ).where(reserved_work_condition(), or_(
        GithubWorkItem.owner_slot_id.in_(slot_ids), GithubWorkItem.handoff_target_slot_id.in_(slot_ids),
    )))
    busy = set()
    for owner_slot_id, target_slot_id, handoff_state in reserved:
        busy.add(owner_slot_id)
        if handoff_state == "pending":
            busy.add(target_slot_id)

    rows = []
    for repo, issues in listed.items():
        scope = repositories[repo]
        routes = await milestone_routes(db, scope)
        blocked = await _blocked_admission_numbers(db, scope, [number for number, _ in issues])
        for number, issue in issues:
            reason, lanes = _not_started_reason(issue, scope, routes, number in blocked, builders, busy)
            rows.append(wire.WorkNotStartedIssue(
                issue_number=number, title=issue.title, labels=list(issue.labels), reason=reason, lanes=lanes,
                repository=wire.GithubIdentity(owner=scope.repo_owner, name=scope.repo_name),
                dependencies=dependencies.of_issue(scope.id, number) if dependencies else None,
            ))
    return [row for row in rows if needs_attention(row.dependencies)] if filters.dependency else rows


def _not_started_reason(issue, scope, routes, blocked, builders, busy):
    if not scope.enabled or blocked or not matches_milestone_route(routes, scope.preset_id, issue.milestone):
        return "scope_filtered", []
    if scope.design_label in issue.labels:
        return "design_label", []
    if not has_ready_label(issue.labels, scope.dispatch_label):
        return "dispatch_label_missing", []
    labels = set(issue.labels)
    difficulty = difficulty_from_labels(labels)
    routed = {slot.id: labels.intersection(slot.area_labels or ()) for slot in builders
              if tier_allows_difficulty(slot.capability_tier, difficulty)}
    matched = {slot_id: lanes for slot_id, lanes in routed.items() if lanes}
    if matched and matched.keys() <= busy:
        return "waiting_for_builder", sorted(set().union(*matched.values()))
    return "ready", []


async def work_detail(db, item_id, reader: Reader | None = None):
    rows = (await db.execute(work_query(wire.FactoryFilters()).where(GithubWorkItem.id == item_id))).all()
    if not rows:
        raise FactoryReadError("resource_not_found", 404)
    now = utc_now()
    dependencies = await load_dependencies(db, reader) if reader is not None else None
    work_item, = await work_projections(db, rows, now, dependencies=dependencies)
    return wire.WorkDetailResponse(generated_at=now, work_item=work_item,
        initial_path_comparison=work_item_path_comparison(rows[0][0]))


async def repositories(db, filters, limit, cursor):
    await validate_filters(db, filters)
    after = decode_cursor(cursor, "repositories", filters)
    query = repository_query(filters)
    total = (await db.execute(select(func.count()).select_from(query.subquery()))).scalar_one()
    if after:
        timestamp, row_id, _ = after
        query = query.where(or_(TeamGithubScope.updated_at < timestamp,
                               and_(TeamGithubScope.updated_at == timestamp, TeamGithubScope.id < row_id)))
    rows = (await db.execute(query.order_by(TeamGithubScope.updated_at.desc(), TeamGithubScope.id.desc()).limit(limit + 1))).all()
    has_more, rows = len(rows) > limit, rows[:limit]
    runtime, now = observe_runtime(), utc_now()
    return wire.RepositoryListResponse(generated_at=now, filters=filters, total=total, has_more=has_more,
        next_cursor=encode_cursor("repositories", filters, rows[-1][0]) if has_more else None,
        repositories=await repository_projections(db, rows, runtime, now))


async def repository_detail(db, scope_id):
    rows = (await db.execute(repository_query(wire.FactoryFilters(scope_id=scope_id)))).all()
    if not rows:
        raise FactoryReadError("resource_not_found", 404)
    runtime, now = observe_runtime(), utc_now()
    return wire.RepositoryDetailResponse(generated_at=now,
        repository=(await repository_projections(db, rows, runtime, now))[0])
