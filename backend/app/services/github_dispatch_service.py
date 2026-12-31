"""Routing and dispatch lifecycle for autonomous GitHub dispatch."""
from __future__ import annotations

import enum
import asyncio
import hmac
import logging
import re
import secrets
import subprocess
from collections.abc import AsyncIterator, Awaitable, Collection, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, timezone
from time import monotonic
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, String, and_, cast, exists, func, literal, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.services.factory_delivery_policy import owner_contact_windows
from app.models.database import (
    AgentPaneBinding,
    AgentTeamPreset,
    AgentTeamSlot,
    GithubWorkItem,
    GithubApprovalRequest,
    GithubAttemptScopeRevision,
    GithubRequiredCheckWatch,
    GithubRevisionReview,
    GithubWorkspace,
    MailReceipt,
    MailMessage,
    MailTeamMember,
    MailAgentSession,
    MailPaneLifecycle,
    TeamGithubScope,
)
from app.models.schemas import AgentTeamLaunchRequest
from app.models.schemas import MailMessageCreate, _normalize_verifier_role
from app.services.agent_mail_service import MailDeliveryIntegrityError, agent_mail_service
from app.services.continuation_phase_guidance import PHASE_GUIDANCE
from app.services.agent_team_service import LAUNCH_OUTCOME_UNKNOWN, agent_team_service
from app.services.ready_list_service import has_ready_label
from app.services.team_communication_policy import (
    HUMAN_REVIEW_SUMMARY_GUIDANCE,
    team_communication_guidance,
)
from app.services.github_app_auth_service import (
    GithubAppAuthError,
    github_app_auth_service,
)
from app.services import decision_wait_service as decision_waits
from app.services import end_times, host_settings, required_ci_attention
from app.services.github_approval_service import (
    GithubApprovalError,
    continuation_policy_matches,
    continuation_reasons,
    github_approval_service,
)
from app.services.github_client import github_client
from app.services.github_dispatch_difficulty import (
    difficulty_from_labels, observe_issue_difficulty, tier_allows_difficulty, tier_allows_difficulty_sql,
)
from app.services.github_dispatch_priority import dispatch_order_key, priority_from_labels
from app.services.github_rate_limit_service import GithubRateLimited
from app.services.github_recovery_gate import GithubRecoveryOnlyAttempt
from app.services.github_work_item_disposition_service import pending_dispatch_allowed
from app.services.github_terminal_revision_service import TerminalRevisionContextChanged, lock_terminal_transition
from app.services.instance_identity import read_factory_instance_id
from app.services.other_factory_label_service import (
    OTHER_FACTORY_LABEL, OTHER_FACTORY_NOTE, has_other_ready_label, other_ready_labels,
)
from app.services.session_recovery import recover_session
from app.services.work_item_states import disposition_kind
from app.services.github_workspace_service import (
    _RELEASABLE_STATUSES, retained_review_stop,
    GithubWorkspaceConfigError,
    GithubWorkspaceCredentialRevokeError,
    GithubWorkspaceRemoteError,
    github_workspace_service,
)
from app.services.host_levels import host_levels
from app.services.host_memory import MEMORY_KEY
from app.utils.json_columns import same_value

if TYPE_CHECKING:
    from app.services.dependency_gate import GateRound, StartCheck
    from app.services.dependency_hold_service import WaitingItem
    from app.services.dependency_rules import Evaluation
    from app.services.unstarted_release import Reservation

LEASE_RELEASE_REMINDER_CAP = 4
HANDOFF_QUEUE_TTL = timedelta(minutes=30)


def release_reminder_delay(grace: int, count: int) -> int:
    """Seconds from the previous release reminder to the next one."""
    return max(grace * (1, 1, 4, 15)[count], (0, 240, 900, 3600)[count])


# The release of an unstarted reservation failed (DP-D7c). Such an item is released before anything may send it.
WORKSPACE_NOT_RELEASED = "workspace_not_released"
RESTORING_HOST_HOLDS_NOTE = "Restoring host holds"
_DATETIME_TYPE = datetime

_BUSY_STATUSES = ("dispatched", "verifying")
_LAUNCH_FAILED_STATUSES = {
    "failed",
    "blocked",
    "blocked_provider_unavailable",
    "blocked_agent_mail_not_configured",
    "blocked_opencode_version_unsupported",
    "skipped_disabled",
}
_ATTEMPT_MARKERS = ("dispatch_nonce", "dispatch_head_ref", "dispatch_base_ref")
_LEGACY_HEAD_REF = re.compile(r"deck/slot-[0-9]+/issue-[0-9]+-[0-9a-f]{16}")
_START_IDENTITY_FIELDS = (
    "id", "scope_id", "dispatch_status", "owner_slot_id", "routing_method",
    "dispatch_nonce", "dispatch_attempt", "dispatch_head_ref", "dispatch_base_ref", "dispatched_at",
    "created_at", "handoff_state", "handoff_target_slot_id",
)

# The supported factory has one controller process. Across its concurrent rounds,
# age is never evidence that a running start has ended. After a restart, allow
# four hours for the old start's bounded git, helper, HTTP and round operations.
_START_RECOVERY_GRACE = timedelta(hours=4)
_CONTROLLER_STARTED = monotonic()
_ACTIVE_STARTS: set[int] = set()
_LOCAL_CLAIMS: dict[tuple[int, int], tuple[datetime, int, str]] = {}
_UNKNOWN_START_EFFECTS: dict[int, float] = {}


def _quarantine_start_effects(item_id: int) -> None:
    _UNKNOWN_START_EFFECTS.setdefault(item_id, monotonic() + _START_RECOVERY_GRACE.total_seconds())
    logger.warning("unbriefed_claim_retained item_id=%s reason=acquisition_cancelled_or_changed", item_id)


@contextmanager
def _exclusive_start(item_id: int) -> Iterator[bool]:
    if item_id in _ACTIVE_STARTS:
        yield False
        return
    _ACTIVE_STARTS.add(item_id)
    try:
        yield True
    finally:
        _ACTIVE_STARTS.discard(item_id)


def _what_is_polled(scope: TeamGithubScope) -> tuple[str, str, str, str, frozenset[str]]:
    return (scope.repo_owner.lower(), scope.repo_name.lower(), scope.dispatch_label, scope.base_ref,
            other_ready_labels(scope))


def _item_identity(item: GithubWorkItem) -> tuple:
    return tuple(getattr(item, field) for field in _START_IDENTITY_FIELDS)


def dispatch_ref_contains_private_binding(ref: str | None, nonce: str | None) -> bool:
    """Recognize legacy public refs even after the private binding changes."""
    return bool(ref and ((nonce and nonce in ref) or _LEGACY_HEAD_REF.fullmatch(ref)))


def _identity_value_clause(column, value):
    clause = column == value
    if isinstance(value, _DATETIME_TYPE) and value.microsecond == 0:
        # Legacy SQLite rows can store CURRENT_TIMESTAMP without a fraction.
        # The DateTime bind uses .000000. Accept the equivalent representation
        # only for an exact whole second; do not round nonzero microseconds.
        clause |= cast(column, String) == value.strftime("%Y-%m-%d %H:%M:%S")
    return clause


def _item_identity_clause(identity: tuple):
    return and_(*(_identity_value_clause(getattr(GithubWorkItem, field), value)
                  for field, value in zip(_START_IDENTITY_FIELDS, identity)))


def refused_workspace_is_kept():
    """The workspace lacked a merge, and its release has not worked yet. The item can have no attempt (#2701)."""
    return and_(
        GithubWorkItem.dispatch_status == "pending",
        GithubWorkItem.pending_reason.is_not_distinct_from(WORKSPACE_NOT_RELEASED),
        GithubWorkItem.dependency_hold["source"].as_string().is_not_distinct_from("workspace"),
    )


def _held_start_is_reserved():
    """An item that has started waits with its workspace. After a retry it can have no attempt (#2701)."""
    return and_(
        GithubWorkItem.dispatch_status == "pending", GithubWorkItem.first_brief_at.is_not(None),
        GithubWorkItem.dependency_hold.is_not(None),
        exists(select(GithubWorkspace.id).where(
            GithubWorkspace.leased_item_id == GithubWorkItem.id).correlate(GithubWorkItem)),
    )


def occupied_work_condition():
    """Work that reserves its owner, even before a launch result is known."""
    return or_(
        GithubWorkItem.dispatch_status.in_(_BUSY_STATUSES),
        (GithubWorkItem.dispatch_status == "pending")
        & GithubWorkItem.dispatch_nonce.is_not(None),
        refused_workspace_is_kept(), _held_start_is_reserved(),
        GithubWorkItem.dispatch_status.in_(("escalated", "failed"))
        & GithubWorkItem.dispatch_nonce.is_not(None)
        & exists(select(GithubWorkspace.id).where(
            GithubWorkspace.leased_item_id == GithubWorkItem.id,
        ).correlate(GithubWorkItem)),
    )


def reserved_work_condition():
    """Capacity includes both sides of a pending handoff."""
    return occupied_work_condition() | (GithubWorkItem.handoff_state == "pending")


def _live_queued_handoffs(now: datetime):
    return (
        select(GithubWorkItem.id)
        .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
        .where(
            GithubWorkItem.handoff_state == "queued",
            GithubWorkItem.handoff_expires_at > end_times.open_after(now),
            GithubWorkItem.owner_slot_id.is_not(None),
            GithubWorkItem.retry_requested_at.is_(None),
            occupied_work_condition(),
            TeamGithubScope.enabled.is_(True),
        )
    )


def _eligible_handoff_target(target_id: int, preset_id: int):
    return exists(select(AgentTeamSlot.id).where(
        AgentTeamSlot.id == target_id,
        AgentTeamSlot.preset_id == preset_id,
        AgentTeamSlot.enabled.is_(True),
        _eligible_owner_condition(preset_id),
        tier_allows_difficulty_sql(AgentTeamSlot.capability_tier, GithubWorkItem.issue_difficulty),
    ).correlate(GithubWorkItem))


def _require_handoff_tier(tier: str | None, difficulty: str | None) -> None:
    if not tier_allows_difficulty(tier, difficulty):
        code = "handoff_target_below_difficulty"
        raise ResumeAttemptError(code, code)


async def _lock_dispatch_team(db: AsyncSession, preset_id: int) -> None:
    # Close the read transaction before taking the SQLite writer / PostgreSQL row lock.
    await db.commit()
    await db.execute(update(AgentTeamPreset).where(
        AgentTeamPreset.id == preset_id,
    ).values(updated_at=AgentTeamPreset.updated_at))


DISPATCH_STATUSES = frozenset(
    {
        "pending",
        "dispatched",
        "verifying",
        "ready_for_review",
        "awaiting_human_review",
        "merged",
        "completed",
        "cancelled",
        "escalated",
        "failed",
    }
)

ESCALATION_REASONS = frozenset(
    {
        "plan_blocked",
        "launch_outcome_unknown",
        "approval_rounds_exhausted",
        "leader_offline",
        "owner_offline",
        "brief_unread",
        "leader_ack_timeout",
        "owner_idle_timeout",
        "owner_observation_unavailable",
        "integration_update_conflict",
        "retry_count_exhausted",
        "review_rounds_exhausted",
        "continuation_revision_exhausted",
        "amendment_budget_exhausted",
        "continuation_budget_exhausted",
        "continuation_invalid_state",
        "continuation_pr_identity_invalid",
        "dispatch_label_removed",
        "abandoned_by_operator",
        "prepared_owner_unavailable",
        "pr_closed_unmerged",
    }
)


def restored_escalation_reason(revision) -> str:
    """The reason an attempt returns to escalation with when its revision ends (#1139).

    A scope amendment starts from a healthy attempt, so its originating reason is empty; the attempt then needs a
    fresh bounded proposal, which is "plan_blocked", the Leader-cancel path's fallback too. Never empty.
    """
    return revision.originating_escalation_reason or "plan_blocked"

NO_ELIGIBLE_OWNER_NOTE = (
    "No eligible owner: no enabled implementer slot matches this issue. "
    "The Leader and coordinator slots never own an item."
)
DIFFICULTY_ABOVE_TIER_NOTE = "Issue difficulty exceeds the capability tier of the available routing candidates."


_ROLE_TRIM = " \t\r\n"
# Slots that review. They take an issue only when one of their area labels names it (#3503).
_REVIEWER_ROLES = frozenset({"verifier", "design-verifier", "reviewer"})
NO_AREA_LABELS = "no_area_labels"  # the routing method of a team that has no area labels
_NOTED_LABELS = 10


def _ineligible_owner(slot: AgentTeamSlot, leader_slot_id: int | None) -> bool:
    """The Leader approves every plan, and a coordinator never builds, so neither may own an item."""
    return slot.id == leader_slot_id or (slot.role or "").strip(_ROLE_TRIM).lower() == "coordinator"


def reviewer_roles(scope: TeamGithubScope) -> frozenset[str]:
    return _REVIEWER_ROLES.union(scope.verifier_roles or ())


def builders_for(
    slots: Iterable[AgentTeamSlot], labels: Collection[str], difficulty: str | None, leader_slot_id: int | None,
    reviewers: Collection[str],
) -> tuple[list[AgentTeamSlot], list[AgentTeamSlot], list[AgentTeamSlot]]:
    """The enabled builders by position, those that may take this difficulty, and those that may take this issue.

    An area label names the builders of an issue. When no builder has an area label or an expertise text, each one may
    take it, except the ``reviewers``: the owner of an item cannot accept its head (#3503).
    """
    slots = list(slots)
    enabled = sorted((slot for slot in slots if slot.enabled and not _ineligible_owner(slot, leader_slot_id)),
                     key=lambda slot: slot.position)
    has_leader = any(slot.id == leader_slot_id and slot.enabled for slot in slots)
    unlabelled = has_leader and not any(slot.area_labels or slot.expertise for slot in enabled)
    if unlabelled:
        enabled = [slot for slot in enabled if _normalize_verifier_role(slot.role or "") not in reviewers]
    eligible = [slot for slot in enabled if tier_allows_difficulty(slot.capability_tier, difficulty)]
    if unlabelled:
        return enabled, eligible, eligible
    return enabled, eligible, [slot for slot in eligible if set(labels).intersection(slot.area_labels or [])]


def _no_owner_note(slots: Iterable[AgentTeamSlot], leader_slot_id: int | None, reviewers: Collection[str]) -> str:
    """What is missing, and where to change it."""
    builders = builders_for(slots, (), None, leader_slot_id, reviewers)[0]
    if not builders:
        return ("No eligible owner: the team has no enabled builder. The Leader, coordinators and reviewers do not "
                "build. Enable or add a builder on the Members tab of the team.")
    labels = list(dict.fromkeys(label for slot in builders for label in slot.area_labels or ()))
    if not labels:
        return ("No eligible owner: no builder has an area label, and an expertise text does not route an issue. "
                "Set area labels on the Members tab of the team.")
    more = f" and {len(labels) - _NOTED_LABELS} more" if len(labels) > _NOTED_LABELS else ""
    return (f"No eligible owner: the issue has none of the area labels of the team "
            f"({', '.join(labels[:_NOTED_LABELS])}{more}). Add one of them to the issue.")


def _eligible_owner_condition(preset_id: int):
    """The same rule as _ineligible_owner, for a conditional write against the current rows."""
    leader_id = select(AgentTeamPreset.leader_slot_id).where(AgentTeamPreset.id == preset_id).scalar_subquery()
    return and_(
        AgentTeamSlot.id.is_distinct_from(leader_id),
        func.lower(func.trim(func.coalesce(AgentTeamSlot.role, ""), _ROLE_TRIM)) != "coordinator",
    )

logger = logging.getLogger(__name__)


class AttemptState(enum.Enum):
    UNPREPARED = "unprepared"
    PREPARED = "prepared"


class PartiallyPreparedAttempt(ValueError):
    def __init__(self, item_id: int, detail: str):
        self.item_id = item_id
        self.detail = detail
        super().__init__(f"work item {item_id} has a partial dispatch attempt: {detail}")


class HandoffExternalEffectError(ValueError):
    """R07: handoff acceptance failed after an external stage began.

    The SQL acceptance rolled back. ``effects`` keeps each known external
    stage: push access, worktree identity and restoration.
    """

    def __init__(self, detail: str, effects: dict[str, str]):
        self.effects = dict(effects)
        super().__init__(detail)

    @property
    def uncertain(self) -> bool:
        return (self.effects.get("restoration") == "restore_failed"
                or (self.effects.get("worktree_identity") == "unknown"
                    and self.effects.get("restoration") != "restored"))


async def observe_work_lifecycle(
    db, *, item, from_status: str | None, to_status: str, source: str
) -> None:
    """Record one forward lifecycle transition with attempt identity.

    The event is flushed in the caller's transaction and commits with the
    transition. An audit-write failure surfaces and rolls back the change.
    """
    from app.services import factory_audit_service as _audit
    await _audit.record_event(
        db,
        event_kind="work_lifecycle",
        source=source,
        occurred_at=datetime.utcnow(),
        actor=_audit.derive_actor(actor_kind="scheduler", scheduler="github_dispatch_scheduler"),
        item_id=item.id,
        scope_id=item.scope_id,
        before_values={"dispatch_status": from_status} if from_status else None,
        after_values={"dispatch_status": to_status,
                      "active_scope_revision": item.active_scope_revision},
        # C12: the launch identity is the start boundary of this attempt.
        context_snapshot={"launch_attempt": _audit.launch_attempt_key(item.id, item.launch_id)},
        action_outcome="applied",
        sanitized_reason=f"lifecycle transition to {to_status}",
        correlation_id=f"lifecycle:{item.id}:{to_status}:{datetime.utcnow().isoformat()}",
    )


class ResumeAttemptError(ValueError):
    def __init__(self, block_code: str, detail: str):
        self.block_code = block_code
        super().__init__(detail)


class BriefNotStored(RuntimeError):
    """The assignment Mail of this start is not in the database, so nothing may be launched."""


class StartRefused(Exception):
    """Something that the start check relied on changed before the brief was stored. Nothing was sent or launched."""

    def __init__(self, evaluation: Evaluation | None = None, *, host_reason: str | None = None):
        super().__init__("The start is not current")
        self.evaluation = evaluation  # the new decision, when it is another one
        self.host_reason = host_reason


@dataclass(frozen=True)
class CheckedStart:
    """What the start check let go. The transaction that stores the brief compares it with the current rows."""

    check: StartCheck
    polled: tuple[str, str, str, str, frozenset[str]]
    preset_id: int
    acquisition: tuple = field(repr=False)  # with the lease token
    require_autonomy: bool
    mark_event_id: int | None  # of the mark that the start check judged


class GithubAuthModeUnresolved(RuntimeError):
    pass


@dataclass(frozen=True)
class PreparedAttempt:
    owner_slot_id: int
    routing_method: str
    dispatch_nonce: str
    dispatch_head_ref: str
    dispatch_base_ref: str
    approval_round: int


@dataclass(frozen=True)
class AckEvidence:
    ok: bool
    reason: str
    approver_member_id: int | None = None
    evidence_message_id: int | None = None
    approval_round: int | None = None


@dataclass(frozen=True)
class RetryEligibility:
    allowed: bool
    block_code: str | None = None


def attempt_state(item: GithubWorkItem) -> AttemptState:
    markers = [getattr(item, column) for column in _ATTEMPT_MARKERS]
    if all(marker is None for marker in markers) and item.approval_round_count == 0:
        return AttemptState.UNPREPARED
    markers_complete = (
        all(marker is not None for marker in markers)
        and item.approval_round_count >= 1
    )
    identity_complete = item.owner_slot_id is not None and bool(item.routing_method)
    if markers_complete and identity_complete:
        return AttemptState.PREPARED
    raise PartiallyPreparedAttempt(
        item.id,
        f"nonce={markers[0] is not None} head={markers[1] is not None} "
        f"base={markers[2] is not None} "
        f"round={item.approval_round_count} owner={item.owner_slot_id} "
        f"routing={item.routing_method!r}",
    )


def prepared_attempt_from_row(item: GithubWorkItem) -> PreparedAttempt:
    if attempt_state(item) is not AttemptState.PREPARED:
        raise AssertionError("attempt state changed during prepared-row validation")
    owner_slot_id = item.owner_slot_id
    routing_method = item.routing_method
    dispatch_nonce = item.dispatch_nonce
    dispatch_head_ref = item.dispatch_head_ref
    dispatch_base_ref = item.dispatch_base_ref
    if (
        owner_slot_id is None
        or not routing_method
        or dispatch_nonce is None
        or dispatch_head_ref is None
        or dispatch_base_ref is None
    ):
        raise PartiallyPreparedAttempt(item.id, "prepared attempt fields became incomplete")
    return PreparedAttempt(
        owner_slot_id=owner_slot_id,
        routing_method=routing_method,
        dispatch_nonce=dispatch_nonce,
        dispatch_head_ref=dispatch_head_ref,
        dispatch_base_ref=dispatch_base_ref,
        approval_round=item.approval_round_count,
    )


class GithubDispatchService:
    async def _update_current_item(
        self, db: AsyncSession, item: GithubWorkItem, identity: tuple, *, locked: bool = False, **values,
    ) -> bool:
        """A delayed writer cannot revive a cancelled or replaced start. ``locked``: stay in the caller's transaction."""
        if not locked:
            await db.commit()  # Close a WAL read snapshot before the conditional write.
        result = await db.execute(update(GithubWorkItem).where(
            _item_identity_clause(identity),
        ).values(**values, updated_at=datetime.utcnow())
            .execution_options(synchronize_session=False))
        if result.rowcount != 1:
            await db.commit()
        await db.refresh(item)
        return result.rowcount == 1

    async def _escalate_current_item(
        self, db: AsyncSession, item: GithubWorkItem, identity: tuple,
        reason: str, note: str | None = None, *, launch_id: int | None = None,
    ) -> bool:
        """Escalate only the current start. A ``launch_id`` is saved with it."""
        # The conditional update takes the item writer lock before the escalation can persist state.
        launch_id = item.launch_id if launch_id is None else launch_id
        if not await self._update_current_item(db, item, identity, launch_id=launch_id):
            return False
        owner_may_be_active = item.dispatch_status == "dispatched" and item.owner_slot_id is not None
        applied = self._apply_escalation(item, reason, note)
        await db.commit()
        if applied:
            await self._notify_committed_escalation(db, item, reason, note, owner_may_be_active=owner_may_be_active)
        return True

    async def _notify_committed_escalation(
        self, db: AsyncSession, item: GithubWorkItem, reason: str, note: str | None, *, owner_may_be_active: bool,
    ) -> None:
        """Send the notice of an escalation that is committed.

        From that commit on another writer can decide about the item. So a notice that fails is only logged, and never
        writes the escalation again.
        """
        try:
            await self._send_escalation_notice(db, item, reason, note, owner_may_be_active=owner_may_be_active)
            await db.commit()
        except Exception as error:
            await recover_session(db, error, discard=True)
            logger.exception("Failed to send autonomous dispatch escalation notification for item %s", item.id)

    @staticmethod
    def retry_eligibility(
        item: GithubWorkItem,
        *,
        pending_approval: bool,
    ) -> RetryEligibility:
        if item.dispatch_status != "escalated":
            return RetryEligibility(False, "not_escalated")
        if disposition_kind(item.dispatch_status, item.attention_disposition) == "split":
            return RetryEligibility(False, "work_item_split")
        if item.active_scope_revision > 0:
            return RetryEligibility(False, "active_continuation")
        if pending_approval:
            return RetryEligibility(False, "approval_pending")
        if item.pr_number is not None:
            return RetryEligibility(False, "pr_preserved")
        return RetryEligibility(True)

    async def _activate_scope_amendment(self, db, item, scope, revision, *, owner_id, owner_slot_id, lease_token, actor):
        request = await db.get(GithubApprovalRequest, revision.approval_request_id)
        if not request:
            raise ValueError("continuation_not_approved")
        github_approval_service.verify_amendment_binding(request, revision)
        context, owner, leader, workspace = await github_approval_service.healthy_scope_context(db, item, scope)
        await github_approval_service.bind_actor_session(db, context, actor)
        if (owner.id != owner_id or owner.team_slot_id != owner_slot_id
                or request.owner_member_id != owner_id or request.leader_member_id != leader.id
                or request.approval_round != item.approval_round_count or request.status != "approved"
                or workspace.id != revision.expected_workspace_id
                or not hmac.compare_digest(lease_token, workspace.lease_token)
                or not github_approval_service.lease_token_matches(lease_token, revision.expected_lease_token_hash)):
            raise ValueError("stale_amendment_context")
        if revision.status == "active" and item.active_scope_revision == revision.revision and item.ack_received_at:
            return False
        if (revision.status != "approved" or not revision.delivery_message_id or not revision.delivered_at
                or not request.decision_message_id or end_times.ended(revision.expires_at, datetime.utcnow())
                or item.active_scope_revision != revision.previous_scope_revision):
            raise ValueError("continuation_not_approved")
        if reason := self._host_wait_reason():
            raise ValueError(reason)
        delivery = await db.get(MailMessage, revision.delivery_message_id)
        if not delivery or not github_approval_service.matches_linked_continuation_delivery_message(
                request, revision, delivery, delivery_key=f"github-scope:{revision.id}:delivery"):
            raise ValueError("continuation_delivery_link_mismatch")
        guards = github_approval_service.amendment_revision_conditions(revision)
        previous = None
        previous_status = None
        if revision.previous_scope_revision:
            previous = await db.scalar(select(GithubAttemptScopeRevision).where(
                GithubAttemptScopeRevision.work_item_id == item.id,
                GithubAttemptScopeRevision.dispatch_nonce == item.dispatch_nonce,
                GithubAttemptScopeRevision.revision == revision.previous_scope_revision))
            if not previous or previous.status not in {"active", "completed", "superseded"}:
                raise ValueError("amendment_prior_revision_unsettled")
            previous_status = previous.status
        base = await github_approval_service.amendment_base_paths(db, item, owner, leader)
        if base != revision.amendment_base_paths:
            raise ValueError("amendment_baseline_unverifiable")
        head, tree = await github_approval_service.amendment_head(scope, item, workspace)
        if head != revision.baseline_head_sha or tree != revision.baseline_tree_sha:
            raise ValueError("amendment_head_changed")
        await github_approval_service.claim_healthy_scope_context(db, context)
        await github_approval_service.validate_amendment_budget(db, item, scope, revision)
        if end_times.ended(revision.expires_at, datetime.utcnow()):
            await db.rollback()
            raise ValueError("continuation_request_expired")
        if previous is not None:
            old_result = await db.execute(update(GithubAttemptScopeRevision).where(
                GithubAttemptScopeRevision.id == previous.id,
                GithubAttemptScopeRevision.status == previous_status,
                GithubAttemptScopeRevision.owner_member_id == previous.owner_member_id,
                GithubAttemptScopeRevision.owner_slot_id == previous.owner_slot_id,
                same_value(GithubAttemptScopeRevision.allowed_paths, revision.amendment_base_paths),
            ).values(status="superseded").execution_options(synchronize_session=False))
            if old_result.rowcount != 1:
                await db.rollback()
                raise ValueError("stale_amendment_context")
        now = datetime.utcnow()
        new_result = await db.execute(update(GithubAttemptScopeRevision).where(*guards,
            exists(select(GithubApprovalRequest.id).where(
                GithubApprovalRequest.id == request.id, GithubApprovalRequest.status == "approved",
                GithubApprovalRequest.request_fingerprint == request.request_fingerprint,
                GithubApprovalRequest.approval_round == context["approval_round_count"],
                GithubApprovalRequest.decision_message_id == request.decision_message_id,
            )),
        ).values(status="active", acknowledged_at=now).execution_options(synchronize_session=False))
        values = dict(active_scope_revision=revision.revision, attempt_phase=revision.phase,
            dispatch_status="dispatched", ack_received_at=now, ack_approver_member_id=leader.id,
            ack_approval_round=request.approval_round, ack_enforcement_epoch=1,
            ack_evidence_message_id=request.decision_message_id,
            continuation_activated_at=now, continuation_nudged_at=None, last_nudge_at=None,
            status_note=f"Active scope amendment revision {revision.revision}: {revision.summary}", updated_at=now)
        item_result = await db.execute(update(GithubWorkItem).where(
            *github_approval_service.healthy_scope_conditions(context)).values(
                active_scope_revision=values["active_scope_revision"], attempt_phase=values["attempt_phase"],
                dispatch_status="dispatched", ack_received_at=values["ack_received_at"],
                ack_approver_member_id=values["ack_approver_member_id"],
                ack_approval_round=values["ack_approval_round"], ack_enforcement_epoch=values["ack_enforcement_epoch"],
                ack_evidence_message_id=values["ack_evidence_message_id"],
                continuation_activated_at=values["continuation_activated_at"],
                continuation_nudged_at=None, last_nudge_at=None, status_note=values["status_note"],
                initial_paths_readiness=None, updated_at=now)
            .execution_options(synchronize_session=False))
        workspace_result = await db.execute(update(GithubWorkspace).where(
            GithubWorkspace.id == context["workspace_id"],
            GithubWorkspace.leased_item_id == item.id, GithubWorkspace.scope_id == scope.id,
            GithubWorkspace.lease_token == lease_token, GithubWorkspace.leased_at == context["leased_at"],
        ).values(lease_last_owner_contact_at=now, updated_at=now).execution_options(synchronize_session=False))
        receipt_result = await db.execute(update(MailReceipt).where(
            MailReceipt.message_id == revision.delivery_message_id, MailReceipt.member_id == owner_id,
        ).values(read_at=func.coalesce(MailReceipt.read_at, now), acked_at=func.coalesce(MailReceipt.acked_at, now))
            .execution_options(synchronize_session=False))
        if (new_result.rowcount != 1 or item_result.rowcount != 1
                or workspace_result.rowcount != 1 or receipt_result.rowcount != 1):
            await db.rollback()
            raise ValueError("stale_amendment_context")
        from app.services import factory_audit_service as audit
        await audit.record_event(db, event_kind="continuation_owner_ack",
            source="github_dispatch_service._activate_scope_amendment", occurred_at=now,
            actor=actor or audit.derive_actor(actor_kind="member", member_id=owner_id),
            scope_id=scope.id, item_id=item.id, revision_id=revision.id, request_id=request.id,
            before_values={"status": "approved"}, after_values={"status": "active", "origin_kind": "scope_amendment"},
            action_outcome="applied", sanitized_reason="scope amendment acknowledged",
            operation_id=f"continuation_owner_ack:revision:{revision.id}",
            correlation_id=f"continuation_owner_ack:revision:{revision.id}")
        final_context = dict(context)
        final_context.update({key: value for key, value in values.items() if key in context})
        await github_approval_service.claim_healthy_scope_context(db, final_context)
        if end_times.ended(revision.expires_at, datetime.utcnow()):
            await db.rollback()
            raise ValueError("continuation_request_expired")
        if reason := self._host_wait_reason():
            await db.rollback()
            raise ValueError(reason)
        await db.commit()
        await db.refresh(item)
        await db.refresh(revision)
        return True

    async def _continuation_ack(self, db, item, scope, revision) -> tuple[tuple, GithubApprovalRequest | None]:
        """The approval that the owner's acknowledgement of a continuation records on a stopped item (#3426).

        A scope amendment clears the item's acknowledgement and starts a new approval round. An approved continuation
        that replaces it carries the current Leader's approval of that round, so the item records it, as an amendment
        does. The guards keep it true in the activation write. A diagnostic approves no work to merge, and an
        acknowledgement that is still present stays. The merge gate reads all of this again.

        The item must still have its earlier enforced approval (``ack_enforcement_epoch``). An amendment request keeps
        it; a rejected first plan, a handoff and a retry clear it. A continuation approves only its own paths, so it
        never stands in for a plan that nobody approved.
        """
        if (revision.phase != "implementation" or item.ack_received_at is not None
                or item.ack_enforcement_epoch != 1):
            return (), None
        _owner, leader = await agent_mail_service._dispatch_participants(db, item)
        request = await db.get(GithubApprovalRequest, revision.approval_request_id, populate_existing=True)
        if leader is None or request is None or request.decision_message_id is None:
            return (), None
        approved = (
            GithubApprovalRequest.id == request.id, GithubApprovalRequest.status == "approved",
            GithubApprovalRequest.request_kind == "continuation",
            GithubApprovalRequest.scope_revision_id == revision.id,
            GithubApprovalRequest.work_item_id == item.id,
            GithubApprovalRequest.dispatch_nonce == revision.dispatch_nonce,
            GithubApprovalRequest.owner_member_id == revision.owner_member_id,
            GithubApprovalRequest.leader_member_id == leader.id,
            GithubApprovalRequest.approval_round == item.approval_round_count,
            GithubApprovalRequest.decision_message_id == request.decision_message_id,
            exists(select(AgentTeamPreset.id).where(
                AgentTeamPreset.id == scope.preset_id, AgentTeamPreset.leader_slot_id == leader.team_slot_id)),
        )
        if await db.scalar(select(GithubApprovalRequest.id).where(*approved)) is None:
            return (), None
        guards = (GithubWorkItem.ack_received_at.is_(None), GithubWorkItem.ack_enforcement_epoch == 1,
                  GithubWorkItem.approval_round_count == request.approval_round,
                  exists(select(GithubApprovalRequest.id).where(*approved)))
        return guards, request

    async def activate_continuation_revision(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        scope: TeamGithubScope,
        revision: GithubAttemptScopeRevision,
        *,
        authenticated_owner_member_id: int,
        authenticated_owner_slot_id: int,
        dispatch_nonce: str,
        lease_token: str,
        actor: dict | None = None,
    ) -> bool:
        """Activate an approved continuation revision on the owner's ACK.

        A caller that supplies its trusted ``actor`` gets one applied ACK
        lifecycle fact in the activation commit. An exact replay writes
        nothing and records nothing.
        """
        await db.refresh(item)
        await db.refresh(revision)
        if revision.recovery_checkpoint_stage not in (None, "ack_open"):
            raise ValueError("recovery_checkpoint_paused")
        if item.scope_id != scope.id or revision.work_item_id != item.id:
            raise ValueError("scope_revision_not_found")
        if item.dispatch_nonce != dispatch_nonce or revision.dispatch_nonce != dispatch_nonce:
            raise ValueError("stale_nonce")
        owner = await self._owner_member(db, item)
        if (
            owner is None
            or owner.id != authenticated_owner_member_id
            or item.owner_slot_id != authenticated_owner_slot_id
            or revision.owner_member_id != authenticated_owner_member_id
            or revision.owner_slot_id != authenticated_owner_slot_id
        ):
            raise ValueError("not_item_owner")
        workspace = await github_workspace_service.get_leased_workspace(db, item.id)
        if (
            workspace is None
            or workspace.id != revision.expected_workspace_id
            or workspace.lease_token is None
        ):
            raise ValueError("workspace_lease_changed")
        if not hmac.compare_digest(workspace.lease_token, lease_token):
            raise ValueError("lease_token_mismatch")
        if not github_approval_service.lease_token_matches(
            lease_token,
            revision.expected_lease_token_hash,
        ):
            raise ValueError("workspace_lease_changed")
        if revision.origin_kind == "scope_amendment":
            return await self._activate_scope_amendment(db, item, scope, revision,
                owner_id=authenticated_owner_member_id, owner_slot_id=authenticated_owner_slot_id,
                lease_token=lease_token, actor=actor)
        if (
            revision.status == "active"
            and item.active_scope_revision == revision.revision
            and item.attempt_phase == revision.phase
            and item.dispatch_status == "dispatched"
        ):
            return False
        now = datetime.utcnow()
        if (
            revision.status == "expired"
            or end_times.ended(revision.expires_at, now)
        ):
            raise ValueError("continuation_request_expired")
        if revision.status != "approved":
            raise ValueError("continuation_not_approved")
        if revision.delivery_message_id is None or revision.delivered_at is None:
            raise ValueError("continuation_delivery_pending")
        if item.dispatch_status != "escalated":
            raise ValueError("continuation_not_escalated")
        if item.escalation_reason != revision.originating_escalation_reason:
            raise ValueError("continuation_escalation_changed")
        if item.pr_number is None:
            raise ValueError("continuation_pr_required")
        if reason := self._host_wait_reason():
            raise ValueError(reason)

        await db.refresh(scope, attribute_names=["continuation_enabled", "continuation_allowed_reasons"])
        if item.escalation_reason not in continuation_reasons(scope):
            raise ValueError("continuation_reason_not_allowed")
        policy_matches = continuation_policy_matches(scope)

        token = await github_approval_service.github_read_token(scope)
        pull = await github_client.get_pull(
            scope.repo_owner,
            scope.repo_name,
            item.pr_number,
            token=token,
        )
        if pull.get("state") != "open":
            raise ValueError("continuation_pr_not_open")
        head = pull.get("head")
        head_sha = head.get("sha") if isinstance(head, dict) else None
        snapshot = await github_client.get_commit_snapshot(
            scope.repo_owner,
            scope.repo_name,
            head_sha,
            token=token,
        )
        if snapshot.sha != revision.baseline_head_sha:
            raise ValueError("continuation_head_changed")
        confirmed_pull = await github_client.get_pull(
            scope.repo_owner,
            scope.repo_name,
            item.pr_number,
            token=token,
        )
        confirmed_head = confirmed_pull.get("head")
        confirmed_head_sha = (
            confirmed_head.get("sha") if isinstance(confirmed_head, dict) else None
        )
        if confirmed_pull.get("state") != "open" or confirmed_head_sha != snapshot.sha:
            raise ValueError("continuation_head_changed")

        ack_guards, ack = await self._continuation_ack(db, item, scope, revision)
        item_result = await db.execute(
            update(GithubWorkItem)
            .where(
                GithubWorkItem.id == item.id,
                GithubWorkItem.dispatch_status == "escalated",
                *ack_guards,
                GithubWorkItem.dispatch_nonce == dispatch_nonce,
                GithubWorkItem.owner_slot_id == authenticated_owner_slot_id,
                GithubWorkItem.pr_number.is_not(None),
                GithubWorkItem.escalation_reason
                == revision.originating_escalation_reason,
                policy_matches,
                GithubWorkItem.active_scope_revision < revision.revision,
            )
            .values(
                active_scope_revision=revision.revision,
                attempt_phase=revision.phase,
                dispatch_status="dispatched",
                continuation_activated_at=now,
                continuation_nudged_at=None,
                pending_reason=None,
                escalation_reason=None,
                last_nudge_at=None,
                status_note=(
                    f"Active continuation revision {revision.revision}: "
                    f"{revision.summary}"
                ),
                updated_at=now,
                ack_received_at=now if ack else GithubWorkItem.ack_received_at,
                ack_approver_member_id=ack.leader_member_id if ack else GithubWorkItem.ack_approver_member_id,
                ack_approval_round=ack.approval_round if ack else GithubWorkItem.ack_approval_round,
                ack_evidence_message_id=ack.decision_message_id if ack else GithubWorkItem.ack_evidence_message_id,
            )
            .execution_options(synchronize_session=False)
        )
        revision_result = await db.execute(
            update(GithubAttemptScopeRevision)
            .where(
                GithubAttemptScopeRevision.id == revision.id,
                GithubAttemptScopeRevision.status == "approved",
                GithubAttemptScopeRevision.dispatch_nonce == dispatch_nonce,
                GithubAttemptScopeRevision.owner_slot_id
                == authenticated_owner_slot_id,
                GithubAttemptScopeRevision.owner_member_id
                == authenticated_owner_member_id,
                GithubAttemptScopeRevision.expected_workspace_id == workspace.id,
                GithubAttemptScopeRevision.recovery_checkpoint_stage.is_(None)
                if revision.recovery_checkpoint_stage is None
                else GithubAttemptScopeRevision.recovery_checkpoint_stage
                == "ack_open",
            )
            .values(status="active", acknowledged_at=now)
            .execution_options(synchronize_session=False)
        )
        workspace_result = await db.execute(
            update(GithubWorkspace)
            .where(
                GithubWorkspace.id == workspace.id,
                GithubWorkspace.scope_id == scope.id,
                GithubWorkspace.leased_item_id == item.id,
                GithubWorkspace.lease_token == lease_token,
                exists(
                    select(GithubWorkItem.id).where(
                        GithubWorkItem.id == item.id,
                        GithubWorkItem.owner_slot_id == authenticated_owner_slot_id,
                        GithubWorkItem.dispatch_nonce == dispatch_nonce,
                    )
                ),
            )
            .values(lease_last_owner_contact_at=now, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        await db.execute(
            update(MailReceipt)
            .where(
                MailReceipt.message_id == revision.delivery_message_id,
                MailReceipt.member_id == authenticated_owner_member_id,
            )
            .values(
                read_at=func.coalesce(MailReceipt.read_at, now),
                acked_at=func.coalesce(MailReceipt.acked_at, now),
            )
            .execution_options(synchronize_session=False)
        )
        if (
            item_result.rowcount != 1
            or revision_result.rowcount != 1
            or workspace_result.rowcount != 1
        ):
            await db.rollback()
            raise ValueError("stale_continuation_context")
        if actor is not None:
            # C09/A12: the owner ACK lifecycle transition records its fact in
            # the activation commit, bound to the immutable revision row.
            from app.services import factory_audit_service as _audit
            operation_id = f"continuation_ack:revision:{revision.id}"
            await _audit.record_event(
                db,
                event_kind="continuation_ack",
                source="github_dispatch_service.activate_continuation_revision",
                occurred_at=now,
                actor=actor,
                scope_id=scope.id,
                item_id=item.id,
                revision_id=revision.id,
                request_id=revision.approval_request_id,
                before_values={"status": "approved", "dispatch_status": "escalated"},
                after_values={"status": "active", "dispatch_status": "dispatched",
                              "phase": revision.phase},
                action_outcome="applied",
                sanitized_reason="continuation revision acknowledged",
                operation_id=operation_id,
                correlation_id=operation_id,
            )
        if reason := self._host_wait_reason():
            await db.rollback()
            raise ValueError(reason)
        await db.commit()
        await db.refresh(item)
        await db.refresh(revision)
        return True

    async def _resolve_scope_auth_mode(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
    ) -> str:
        mode = scope.github_auth_mode
        installation_id = scope.github_app_installation_id
        if mode not in {"unknown", "app", "ambient"}:
            raise GithubAuthModeUnresolved(f"Unsupported GitHub auth mode: {mode}")
        if mode in {"unknown", "ambient"} and installation_id is not None:
            scope.github_app_installation_id = None
            scope.updated_at = datetime.utcnow()
            await db.commit()
            installation_id = None
        if mode == "ambient":
            return mode
        if mode == "app":
            if installation_id is None:
                raise GithubAuthModeUnresolved(
                    "Stored App authentication has no installation id"
                )
            try:
                github_app_auth_service.require_configuration(require_bot_login=True)
            except GithubAppAuthError as exc:
                raise GithubAuthModeUnresolved(str(exc)) from exc
            return mode

        app_id = settings.github_app_id
        key_path = settings.github_app_private_key_path
        bot_login = settings.github_app_bot_login
        if not app_id and not key_path:
            scope.github_auth_mode = "ambient"
            scope.github_app_installation_id = None
            scope.updated_at = datetime.utcnow()
            await db.commit()
            return "ambient"
        if not app_id or not key_path or not bot_login:
            raise GithubAuthModeUnresolved(
                "GitHub App settings are only partially configured"
            )
        try:
            github_app_auth_service.require_configuration(require_bot_login=True)
            resolved_id = await github_app_auth_service.resolve_installation(
                scope.repo_owner, scope.repo_name
            )
        except GithubAppAuthError as exc:
            raise GithubAuthModeUnresolved(str(exc)) from exc
        scope.github_auth_mode = "app" if resolved_id is not None else "ambient"
        scope.github_app_installation_id = resolved_id
        scope.updated_at = datetime.utcnow()
        await db.commit()
        return scope.github_auth_mode

    async def _release_auth_refusal(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        workspace: GithubWorkspace,
        detail: str,
        *,
        keep_lease: bool = False,
        start_identity: tuple | None = None,
    ) -> None:
        if not await self._update_current_item(
            db, item, start_identity or _item_identity(item),
            dispatch_status="pending", pending_reason="queued_auth_mode_unresolved",
            status_note=f"GitHub authentication unresolved for {scope.repo_owner}/{scope.repo_name}: {detail}",
        ):
            return
        if not keep_lease and workspace.leased_at is not None:
            try:
                await github_workspace_service.force_release_acquisition(
                    db,
                    actor_kind="scheduler", actor_scheduler="github_dispatch_scheduler",
                    workspace_id=workspace.id,
                    scope_id=scope.id,
                    item_id=item.id,
                    expected_leased_at=workspace.leased_at,
                    lease_token=workspace.lease_token,
                )
            except GithubWorkspaceCredentialRevokeError as exc:
                item.status_note = str(exc)
        await db.commit()

    async def reset_for_retry(self, db: AsyncSession, item: GithubWorkItem, *, automatic: bool = False) -> None:
        """Request re-dispatch, deferring while the item still holds a lease.

        The deferred path must preserve the escalation reason because PR recovery
        and escalation idempotence both depend on it while the item remains
        escalated.
        """
        await db.refresh(item, with_for_update=True)
        mark = disposition_kind(item.dispatch_status, item.attention_disposition)
        if mark == "split" or (automatic and mark):
            return
        held = (
            await db.execute(
                select(GithubWorkspace).where(
                    GithubWorkspace.leased_item_id == item.id
                )
            )
        ).scalar_one_or_none()
        now = datetime.utcnow()
        if held is not None:
            item.retry_requested_at = now
            item.status_note = (
                "Re-dispatch requested; waiting for the current owner to release "
                f"workspace {held.path}."
            )
            item.updated_at = now
            return
        item.dispatch_status = "pending"
        item.attention_disposition = None
        item.dependency_hold = item.dependency_checked_at = None  # what a poll found out about the mark
        item.escalation_reason = None
        item.pending_reason = None
        item.handoff_state = None
        item.handoff_target_slot_id = None
        item.handoff_expires_at = None
        item.pr_number = None
        for column in _ATTEMPT_MARKERS:
            setattr(item, column, None)
        item.ack_received_at = None
        item.ack_approver_member_id = None
        item.ack_evidence_message_id = None
        item.ack_enforcement_epoch = None
        item.ack_approval_round = None
        item.last_verified_sha = None
        item.verification_head_sha = None
        item.initial_paths_readiness = None
        item.verification_started_at = None
        required_ci_attention.note_readable(item)
        item.merge_wait_head_sha = None
        item.merge_wait_started_at = None
        item.retry_count = 0
        item.approval_round_count = 0
        item.retry_requested_at = None
        item.updated_at = now

    async def can_auto_retry_from_issue_update(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
    ) -> bool:
        if (
            item.pr_number is not None
            or item.active_scope_revision != 0
            or item.retry_requested_at is not None
            or disposition_kind(item.dispatch_status, item.attention_disposition)
        ):
            return False
        pending_approval = (
            await db.execute(
                select(GithubApprovalRequest.id)
                .where(
                    GithubApprovalRequest.work_item_id == item.id,
                    GithubApprovalRequest.status == "pending",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        return pending_approval is None

    async def prepare_attempt(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        *,
        owner_slot_id: int,
        routing_method: str,
        base_ref: str,
        expected_identity: tuple | None = None,
    ) -> PreparedAttempt | None:
        state = attempt_state(item)
        if state is AttemptState.PREPARED:
            return prepared_attempt_from_row(item)
        nonce = secrets.token_hex(8)
        from app.services.factory_delivery_policy import scope_policy
        scope = await db.get(TeamGithubScope, item.scope_id)
        if scope is None:
            raise ValueError("Dispatch scope is missing")
        # Allocate in the guarded writer statement so retries and replacement
        # rows for this repository issue cannot reuse a published generation.
        next_attempt = (
            select(func.coalesce(func.max(GithubWorkItem.dispatch_attempt), 0) + 1)
            .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
            .where(
                func.lower(TeamGithubScope.repo_owner) == scope.repo_owner.lower(),
                func.lower(TeamGithubScope.repo_name) == scope.repo_name.lower(),
                GithubWorkItem.issue_number == item.issue_number,
            )
            .correlate(None)
            .scalar_subquery()
        )
        # Two factories count slots and attempts for themselves, so they could choose the same name (#3544). This is the
        # only place that writes the name. Everything else must take it as it is stored.
        factory = f"{(await read_factory_instance_id(db)).hex[:6]}/" if other_ready_labels(scope) else ""
        head_ref = f"deck/{factory}slot-{owner_slot_id}/issue-{item.issue_number}-g"
        values = dict(
            owner_slot_id=owner_slot_id, routing_method=routing_method, dispatch_nonce=nonce,
            delivery_policy=scope_policy(scope).model_dump(mode="json"),
            delivery_policy_revision=scope.delivery_policy_revision,
            dispatch_attempt=next_attempt, unstarted_attempt=next_attempt,
            dispatch_head_ref=literal(head_ref) + cast(next_attempt, String),
            dispatch_base_ref=base_ref, approval_round_count=1,
        )
        identity = _item_identity(item) if expected_identity is None else expected_identity
        if not await self._update_current_item(db, item, identity, **values):
            return None
        await db.commit()
        return prepared_attempt_from_row(item)

    async def promote_deferred_retries(
        self, db: AsyncSession, scope: TeamGithubScope
    ) -> int:
        """Complete deferred retries whose workspace lease has been released."""
        candidates = (
            await db.execute(
                select(GithubWorkItem)
                .outerjoin(
                    GithubWorkspace,
                    GithubWorkspace.leased_item_id == GithubWorkItem.id,
                )
                .where(
                    GithubWorkItem.scope_id == scope.id,
                    GithubWorkItem.dispatch_status.in_(("escalated", "failed")),
                    GithubWorkItem.retry_requested_at.is_not(None),
                    GithubWorkItem.attention_disposition.is_(None),
                    GithubWorkItem.pr_number.is_(None),
                    GithubWorkItem.active_scope_revision == 0,
                    ~exists(
                        select(GithubApprovalRequest.id).where(
                            GithubApprovalRequest.work_item_id == GithubWorkItem.id,
                            GithubApprovalRequest.status == "pending",
                        )
                    ),
                    GithubWorkspace.id.is_(None),
                )
                .order_by(GithubWorkItem.id)
            )
        ).scalars().all()
        for item in candidates:
            await self.reset_for_retry(db, item)
        if candidates:
            await db.commit()
        return len(candidates)

    async def route_item(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        preset_slots: list[AgentTeamSlot],
        issue_labels: list[str],
        classify=None,
        leader_slot_id: int | None = None,
        *,
        busy_slots: set[int] | None = None,
        session_notes: dict[int, str | None] | None = None,
        reviewers: Collection[str] = _REVIEWER_ROLES,
    ) -> tuple[int | None, str]:
        issue_label_set = set(issue_labels)
        difficulty = difficulty_from_labels(issue_labels) if issue_labels else item.issue_difficulty
        enabled, eligible, area_slots = builders_for(
            preset_slots, issue_label_set, difficulty, leader_slot_id, reviewers)
        if not enabled:
            return None, "no_eligible_owner"
        area_matches = [slot.id for slot in area_slots]
        if area_matches:
            method = "label" if area_slots[0].area_labels else NO_AREA_LABELS
            if len(area_matches) == 1:
                return area_matches[0], method
            chosen = await self._route_shared_area(db, item.id, area_matches, busy_slots, session_notes)
            return chosen, method

        classifiable = [slot for slot in eligible if slot.expertise]
        if classifiable and classify is not None:
            chosen = await classify(item, classifiable)
            if chosen is not None:
                if difficulty is None or any(slot.id == chosen for slot in eligible):
                    return chosen, "classified"
                if any(slot.id == chosen for slot in enabled):
                    return None, "difficulty_above_tier"

        if not eligible or any(
            slot not in eligible and (set(slot.area_labels or []) & issue_label_set
                                      or (classify is not None and slot.expertise))
            for slot in enabled
        ):
            return None, "difficulty_above_tier"
        return None, "no_eligible_owner"

    async def _route_shared_area(
        self, db: AsyncSession, item_id: int, candidates: list[int], busy_slots: set[int] | None,
        session_notes: dict[int, str | None] | None,
    ) -> int:
        # Reserve busy slots for higher-priority work until the next poll.
        busy = busy_slots if busy_slots is not None else set()
        nonbusy = []
        for slot_id in candidates:
            if slot_id in busy:
                continue
            if await self.slot_is_busy(db, slot_id, exclude_item_id=item_id):
                busy.add(slot_id)
            else:
                nonbusy.append(slot_id)
        if not nonbusy:
            return candidates[0]

        notes = session_notes if session_notes is not None else {}
        unchecked = [slot_id for slot_id in nonbusy if slot_id not in notes]
        notes.update(await self._session_ambiguity_notes(db, unchecked))
        # Keep the existing queue reason for the best remaining label match.
        return next((slot_id for slot_id in nonbusy if notes[slot_id] is None), nonbusy[0])

    async def slot_is_busy(
        self, db: AsyncSession, slot_id: int, *, exclude_item_id: int | None = None,
        include_queued_handoffs: bool = True,
    ) -> bool:
        active = (
            await db.execute(
                select(GithubWorkItem.id).where(
                    GithubWorkItem.owner_slot_id == slot_id,
                    occupied_work_condition(),
                    GithubWorkItem.id != exclude_item_id if exclude_item_id is not None else True,
                )
            )
        ).first()
        if active is not None:
            return True
        pending_handoff = (
            await db.execute(
                select(GithubWorkItem.id).where(
                    GithubWorkItem.handoff_state == "pending",
                    GithubWorkItem.id != exclude_item_id if exclude_item_id is not None else True,
                    (GithubWorkItem.owner_slot_id == slot_id)
                    | (GithubWorkItem.handoff_target_slot_id == slot_id),
                )
            )
        ).first()
        if pending_handoff is not None:
            return True
        if not include_queued_handoffs:
            return False
        queued = _live_queued_handoffs(datetime.utcnow()).where(
            GithubWorkItem.handoff_target_slot_id == slot_id,
            GithubWorkItem.id != exclude_item_id if exclude_item_id is not None else True,
        )
        return await db.scalar(queued.limit(1)) is not None

    async def _dispatch_authorized(
        self, db: AsyncSession, scope: TeamGithubScope, *, require_autonomy: bool,
        owner_slot_id: int | None = None,
    ) -> bool:
        await db.refresh(scope)
        preset = await db.get(AgentTeamPreset, scope.preset_id, populate_existing=True)
        leader = await db.get(AgentTeamSlot, preset.leader_slot_id, populate_existing=True) if preset and preset.leader_slot_id else None
        if (not scope.enabled or preset is None or leader is None or not leader.enabled
            or leader.preset_id != scope.preset_id):
            return False
        if owner_slot_id is not None:
            owner = await db.get(AgentTeamSlot, owner_slot_id, populate_existing=True)
            if (owner is None or not owner.enabled or owner.preset_id != scope.preset_id
                    or _ineligible_owner(owner, preset.leader_slot_id)):
                return False
        if require_autonomy:
            from app.services.github_coordination_service import hold_code
            if not preset.autonomy_enabled or hold_code():
                return False
        return True

    @staticmethod
    def _start_conditions(
        scope: TeamGithubScope, identity: tuple, acquisition: tuple, require_autonomy: bool,
    ) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
        """The authority with the exact lease, and the refusal of the difficulty, for a conditional write."""
        difficulty_refusal = exists(select(AgentTeamSlot.id).where(
            AgentTeamSlot.id == identity[3], AgentTeamSlot.preset_id == scope.preset_id,
            ~tier_allows_difficulty_sql(AgentTeamSlot.capability_tier, GithubWorkItem.issue_difficulty),
        ).correlate(GithubWorkItem))
        authority = exists(select(TeamGithubScope.id).join(
            AgentTeamPreset, AgentTeamPreset.id == TeamGithubScope.preset_id,
        ).join(AgentTeamSlot, AgentTeamSlot.id == AgentTeamPreset.leader_slot_id).where(
            TeamGithubScope.id == scope.id, TeamGithubScope.preset_id == scope.preset_id,
            TeamGithubScope.enabled.is_(True), AgentTeamSlot.enabled.is_(True),
            AgentTeamSlot.preset_id == scope.preset_id,
            AgentTeamPreset.autonomy_enabled.is_(True) if require_autonomy else True,
        )) & exists(select(AgentTeamSlot.id).where(
            AgentTeamSlot.id == identity[3], AgentTeamSlot.preset_id == scope.preset_id,
            AgentTeamSlot.enabled.is_(True), _eligible_owner_condition(scope.preset_id),
        )) & exists(select(GithubWorkspace.id).where(
            GithubWorkspace.id == acquisition[0], GithubWorkspace.scope_id == scope.id,
            GithubWorkspace.leased_item_id == acquisition[1],
            _identity_value_clause(GithubWorkspace.leased_at, acquisition[2]),
            GithubWorkspace.lease_token == acquisition[3],
        ))
        return authority, difficulty_refusal

    async def _confirm_start(
        self, db: AsyncSession, item: GithubWorkItem, identity: tuple, start: CheckedStart,
    ) -> bool:
        """Take the writer lock and decide again, without a request. Raises StartRefused.

        True: the caller stores the brief in the same transaction. False: this start has its brief already.
        """
        from app.services.dependency_gate import decide_again
        from app.services.github_coordination_service import hold_code
        from app.services.github_watcher_service import matches_milestone_route, milestone_routes

        await _lock_dispatch_team(db, start.preset_id)
        stored = await self._assignment_stored(db, item, identity)
        if stored and not start.check.evaluation.started:
            return False  # another controller has decided and stored it meanwhile
        scope = await db.get(TeamGithubScope, item.scope_id, populate_existing=True)
        if scope is None or scope.preset_id != start.preset_id or hold_code() or _what_is_polled(scope) != start.polled:
            raise StartRefused
        authority, difficulty_refusal = self._start_conditions(
            scope, identity, start.acquisition, start.require_autonomy)
        current = await db.execute(update(GithubWorkItem).where(
            _item_identity_clause(identity), authority, ~difficulty_refusal,
            GithubWorkItem.attention_disposition["audit_event_id"].as_integer().is_not_distinct_from(
                None if stored else start.mark_event_id),  # the brief takes the mark away
            ~exists().where(AgentTeamPreset.id == start.preset_id, AgentTeamPreset.dispatch_paused.is_(True)),
        ).values(updated_at=GithubWorkItem.updated_at).execution_options(synchronize_session=False))
        if current.rowcount != 1 or not matches_milestone_route(
                await milestone_routes(db, scope), start.preset_id, start.check.route.milestone):
            raise StartRefused
        evaluation = await decide_again(db, start.check, started=item.first_brief_at is not None)
        if not evaluation.same_decision(start.check.evaluation):
            raise StartRefused(evaluation)
        return not stored

    async def _refuse_brief(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem, identity: tuple,
        evaluation: Evaluation | None, *, checked: WaitingItem | None = None,
    ) -> None:
        """The next poll decides again. An item that has started, or an operator hold, keeps the reservation. Commits.

        ``checked``: the item before its start check, when its workspace lacks a merge. When the repository or the branch
        has changed since, the hold of an item that keeps its workspace says only that nothing is known. An unstarted one
        waits for the release.
        """
        from app.services.dependency_gate import refuse_assignment
        from app.services.dependency_hold_service import store_decision, unjudged, waiting_item
        from app.services.github_coordination_service import hold_code

        await db.refresh(item)
        await db.refresh(scope)
        held, source = hold_code(), "workspace" if checked else "assignment"
        if not held and item.first_brief_at is None:
            waiting = waiting_item(scope, item, await github_workspace_service.get_leased_workspace(db, item.id))
            waiting = replace(waiting, scope=checked.scope if checked else waiting.scope)
            await refuse_assignment(db, scope, waiting, identity, evaluation, source=source)
        elif await self._update_current_item(
                db, item, identity, dispatch_status="pending",
                pending_reason="workspace_not_released" if checked and item.first_brief_at is None else None,
        ) and evaluation and (checked or not held):
            waiting = waiting_item(scope, item, None)
            waiting = replace(waiting, scope=checked.scope if checked else waiting.scope)
            if not await store_decision(db, waiting, evaluation, source=source) and checked:
                await db.refresh(scope)
                await store_decision(db, waiting_item(scope, item, None), unjudged(scope, evaluation), source=source)
        await db.commit()

    async def _start_remains_current(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem,
        identity: tuple, workspace: GithubWorkspace, acquisition: tuple,
        *, require_autonomy: bool,
    ) -> bool:
        await db.commit()
        await db.refresh(item)
        await db.refresh(workspace)
        current = (_item_identity(item) == identity and acquisition == (
            workspace.id, workspace.leased_item_id, workspace.leased_at, workspace.lease_token,
        ) and await self._dispatch_authorized(
            db, scope, require_autonomy=require_autonomy, owner_slot_id=item.owner_slot_id,
        ))
        await db.commit()
        if not current:
            return False
        # Authority reads can await. An operator can cancel during those
        # reads. Recheck the complete start and authority in one final write.
        await db.execute(update(AgentTeamPreset).where(
            AgentTeamPreset.id == scope.preset_id,
        ).values(updated_at=AgentTeamPreset.updated_at))
        authority, difficulty_refusal = self._start_conditions(scope, identity, acquisition, require_autonomy)
        result = await db.execute(update(GithubWorkItem).where(
            _item_identity_clause(identity), authority, ~difficulty_refusal,
        ).values(updated_at=GithubWorkItem.updated_at).execution_options(synchronize_session=False))
        if result.rowcount != 1:
            refused = await db.execute(update(GithubWorkItem).where(
                _item_identity_clause(identity), difficulty_refusal,
            ).values(pending_reason="difficulty_above_tier", status_note=DIFFICULTY_ABOVE_TIER_NOTE)
                .execution_options(synchronize_session=False))
            if refused.rowcount == 1:
                await db.refresh(item)
        await db.commit()
        if require_autonomy:
            from app.services.github_coordination_service import hold_code
            if hold_code():
                return False
        return result.rowcount == 1

    async def _claim_dispatch_start(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem,
        *, owner_slot_id: int, routing_method: str, require_autonomy: bool, checked: WaitingItem,
    ) -> bool:
        """Reserve capacity in SQL before any brief or launch can escape. ``checked``: before its start check.

        The no-op preset update takes a writer lock on SQLite and a row lock
        on PostgreSQL. Close the previous read transaction first. The lock is
        held only through local checks and the durable start commit.
        """
        item_id, scope_id, preset_id = item.id, scope.id, scope.preset_id
        expected_identity = _item_identity(item)
        await _lock_dispatch_team(db, preset_id)
        await db.refresh(item, with_for_update=True)
        await db.refresh(scope)
        owner = await db.get(AgentTeamSlot, owner_slot_id, populate_existing=True)
        # Another invocation may already have claimed this exact item. Its
        # lease must remain intact, and its launch must not be repeated.
        if item.dispatch_status != "pending" or expected_identity != _item_identity(item):
            await db.commit()
            return False
        if ((item.attention_disposition or {}).get("audit_event_id") != checked.reservation.mark_event_id
                or item.dependency_hold is not None and (
                    item.first_brief_at is None or item.dependency_hold.get("mark_event_id") is not None)):
            await db.commit()  # it was marked, cleared or held during the start check
            return False
        preset = await db.get(AgentTeamPreset, preset_id, populate_existing=True)
        if scope.preset_id == preset_id and preset is not None and preset.dispatch_paused:
            item.pending_reason = "dispatch_paused"
            await db.commit()
            return False
        if (not await self._dispatch_authorized(db, scope, require_autonomy=require_autonomy)
            or scope.preset_id != preset_id or owner is None or not owner.enabled
            or owner.preset_id != preset_id):
            item.pending_reason = "leader_unavailable"
            await db.commit()
            return False
        if _ineligible_owner(owner, preset.leader_slot_id if preset else None):
            item.pending_reason = "no_eligible_owner"
            item.status_note = NO_ELIGIBLE_OWNER_NOTE
            await db.commit()
            return False
        if not tier_allows_difficulty(owner.capability_tier, item.issue_difficulty):
            item.pending_reason = "difficulty_above_tier"
            item.status_note = DIFFICULTY_ABOVE_TIER_NOTE
            await db.commit()
            return False
        if routing_method == NO_AREA_LABELS and item.first_brief_at is None:
            # The poll read the team at its start. An area label or a role can have changed since then.
            slots = (await db.scalars(select(AgentTeamSlot).where(
                AgentTeamSlot.preset_id == preset_id).execution_options(populate_existing=True))).all()
            if owner not in builders_for(
                    slots, (), item.issue_difficulty, preset.leader_slot_id, reviewer_roles(scope))[2]:
                item.pending_reason = None  # the next poll routes it again
                await db.commit()
                return False
        if await self.slot_is_busy(db, owner_slot_id, exclude_item_id=item_id):
            item.owner_slot_id = owner_slot_id
            item.routing_method = routing_method
            item.pending_reason = "queued_slot_busy"
            await db.commit()
            return False
        if await self.scope_active_count(db, scope_id, exclude_item_id=item_id) >= scope.max_concurrent_dispatched:
            item.pending_reason = "queued_repo_cap"
            await db.commit()
            return False
        # "dispatched" includes the committed start intent. A crash after
        # this boundary requires recovery; it cannot trigger a second launch.
        item.dispatch_status = "dispatched"  # a mark stays until the brief is stored
        item.owner_slot_id = owner_slot_id
        item.routing_method = routing_method
        item.pending_reason = None
        item.dispatched_at = datetime.utcnow()
        item.updated_at = item.dispatched_at
        # Parallel outcomes must not race to allocate the team's first audit
        # identity after both launches. Allocate under the same short lock.
        from app.services.factory_audit_service import context_key_for
        await context_key_for(db, "team", preset_id)
        await context_key_for(db, "scope", scope_id)
        await context_key_for(db, "item", item_id)
        # Record this exact claim before commit, including when the commit's
        # acknowledgement is lost. A rollback leaves no matching claim to recover.
        _LOCAL_CLAIMS[(scope_id, item_id)] = (item.dispatched_at, owner_slot_id, routing_method)
        await db.commit()
        return True

    async def scope_active_count(
        self, db: AsyncSession, scope_id: int, *, exclude_item_id: int | None = None,
    ) -> int:
        return int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(GithubWorkItem)
                    .where(
                        GithubWorkItem.scope_id == scope_id,
                        occupied_work_condition(),
                        GithubWorkItem.id != exclude_item_id if exclude_item_id is not None else True,
                    )
                )
            ).scalar_one()
        )

    def _host_wait_reason(self, *, observe: bool = True) -> str | None:
        holds = host_levels.holds()
        available = self._available_memory_mb()
        policy = host_settings.current()
        reason = None
        if holds.restoring or holds.held - {MEMORY_KEY}:
            reason = "queued_low_disk"
        elif policy.hold_memory and MEMORY_KEY not in host_levels.exceptions() and (
                MEMORY_KEY in holds.held or (available is not None and available < policy.memory_min_mb)):
            reason = "queued_low_memory"
        if observe:
            end_times.observe_host_hold(reason is not None)
        return reason

    def host_warning(self) -> str | None:
        """For a person who starts a team or a Supervisor (#3705): never a folder or a number, and it stops nothing."""
        reason, holds = self._host_wait_reason(observe=False), host_levels.holds()
        if reason is None:
            return None
        if holds.restoring and not holds.held:
            why = "The factory still reads the host after its start."
        elif holds.held - {MEMORY_KEY}:  # the reason of the dispatcher is the disk also while the holds are restored
            why = "A disk of the host is low on space, filling fast, or read-only."
        else:
            why = "The host is low on memory."
        return f"{why} New work waits until this ends. You can start anyway."

    async def _refuse_host_start(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem,
        reservation: Reservation, reason: str,
    ) -> None:
        from app.services.github_coordination_service import hold_code
        from app.services.unstarted_release import release_unstarted

        if hold_code():  # retain the existing operator hold semantics
            if reservation.own_claim:
                await self._refuse_brief(db, scope, item, reservation.identity, None)
            return
        if item.first_brief_at is not None:
            # An earlier attempt may have left work here. Fence the exact new brief against another controller.
            preset_id = scope.preset_id
            await db.commit()
            await _lock_dispatch_team(db, preset_id)
            if await self._assignment_stored(db, item, reservation.identity):
                await db.commit()
                return
            if reason == "queued_low_disk":
                await self._update_current_item(db, item, reservation.identity, locked=True, dispatch_status="pending",
                    pending_reason="queued_low_disk", status_note=RESTORING_HOST_HOLDS_NOTE if host_levels.holds().restoring else None)
            elif reason == "queued_low_memory":
                await self._update_current_item(db, item, reservation.identity, locked=True, dispatch_status="pending",
                    pending_reason="queued_low_memory", status_note=None)
            await db.commit()
            return
        if reason == "queued_low_disk":
            await release_unstarted(db, scope, reservation, then=dict(
                dispatch_status="pending", pending_reason="queued_low_disk",
                status_note=RESTORING_HOST_HOLDS_NOTE if host_levels.holds().restoring else None))
        elif reason == "queued_low_memory":
            await release_unstarted(db, scope, reservation, then=dict(
                dispatch_status="pending", pending_reason="queued_low_memory", status_note=None))

    def _available_memory_mb(self) -> int | None:
        try:
            with open("/proc/meminfo", encoding="utf-8") as meminfo:
                for line in meminfo:
                    name, separator, value = line.partition(":")
                    if name != "MemAvailable" or not separator:
                        continue
                    amount, unit = value.split()
                    if unit.lower() != "kb":
                        return None
                    return int(amount) // 1024
        except (OSError, ValueError):
            return None
        return None

    def _resolve_pane_pid(self, tmux_target: str | None) -> int | None:
        """Resolve a tmux target to its pane pid on a best-effort basis."""
        if not tmux_target:
            return None
        try:
            result = subprocess.run(
                ["tmux", "display-message", "-p", "-t", tmux_target, "#{pane_pid}"],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            logger.warning("could not resolve pane pid for %s", tmux_target)
            return None
        if result.returncode != 0:
            return None
        raw = result.stdout.strip()
        if not raw.isdigit():
            logger.warning(
                "tmux returned no pane pid for %s (stdout=%r) — the lease will "
                "not be auto-reclaimable",
                tmux_target,
                raw,
            )
            return None
        return int(raw)

    async def _retry_failed_releases(self, db: AsyncSession, scope: TeamGithubScope) -> list[int]:
        """Release first, launch later: this poll sends none of the returned items, whatever the release did."""
        from app.services.github_coordination_service import hold_code
        from app.services.unstarted_release import release_unstarted, reservation_of

        items = (await db.scalars(select(GithubWorkItem).where(
            GithubWorkItem.scope_id == scope.id, GithubWorkItem.dispatch_status == "pending",
            GithubWorkItem.pending_reason == WORKSPACE_NOT_RELEASED,
        ).order_by(GithubWorkItem.id).execution_options(populate_existing=True))).all()
        handled = [item.id for item in items]
        if hold_code():
            return handled
        for item in items:
            workspace = await github_workspace_service.get_leased_workspace(db, item.id)
            await release_unstarted(
                db, scope, reservation_of(item, workspace),
                then=dict(dispatch_status="pending", pending_reason=None, status_note=None),
            )
        return handled

    async def _recover_unbriefed_claims(self, db: AsyncSession, scope: TeamGithubScope) -> list[int]:
        """Return abandoned claims before selecting new work. A recovered item starts in a later round."""
        from app.services.github_coordination_service import hold_code
        from app.services.start_evidence import classify_start, read_start_evidence
        from app.services.unstarted_release import release_unstarted, reservation_of

        scope_id = scope.id
        observed_at = datetime.utcnow()
        rows = (await db.scalars(select(GithubWorkItem).where(
            GithubWorkItem.scope_id == scope_id, GithubWorkItem.dispatch_status == "dispatched",
            GithubWorkItem.first_brief_at.is_(None),
        ).execution_options(populate_existing=True))).all()
        claims = {item.id: (item.dispatched_at, item.owner_slot_id, item.routing_method) for item in rows}
        for key in list(_LOCAL_CLAIMS):
            if (key[0] == scope_id and key[1] not in _ACTIVE_STARTS and _LOCAL_CLAIMS[key][0] < observed_at
                    and claims.get(key[1]) != _LOCAL_CLAIMS[key]):
                del _LOCAL_CLAIMS[key]
        handled = []
        for item_id, until in list(_UNKNOWN_START_EFFECTS.items()):
            if monotonic() >= until:
                del _UNKNOWN_START_EFFECTS[item_id]
        for item in rows:
            with _exclusive_start(item.id) as exclusive:
                if not exclusive or hold_code():
                    continue
                item_id = item.id
                try:
                    await db.refresh(item)
                    when = item.dispatched_at
                    if when is None or item.owner_slot_id is None or not item.routing_method:
                        logger.warning("unbriefed_claim_retained item_id=%s reason=incomplete_claim", item_id)
                        continue
                    local_claim = _LOCAL_CLAIMS.get((scope_id, item_id)) == (when, item.owner_slot_id, item.routing_method)
                    if not local_claim and (
                            datetime.utcnow() - when < _START_RECOVERY_GRACE
                            or monotonic() - _CONTROLLER_STARTED < _START_RECOVERY_GRACE.total_seconds()):
                        continue
                    workspace = await github_workspace_service.get_leased_workspace(db, item_id)
                    if workspace is not None:
                        await db.refresh(workspace)
                    reservation = reservation_of(item, workspace)
                    helper = github_workspace_service.group_access_state(item_id, reservation.acquisition)
                    if helper == "live":
                        continue
                    if helper == "unknown":
                        _quarantine_start_effects(item_id)
                    if item_id in _UNKNOWN_START_EFFECTS:
                        continue
                    evidence = next(((row, facts) for row, facts in await read_start_evidence(db)
                                     if row.id == item_id), None)
                    fences = (
                        GithubWorkItem.brief_message_id.is_(None), GithubWorkItem.ack_received_at.is_(None),
                        GithubWorkItem.ack_evidence_message_id.is_(None), GithubWorkItem.ack_approver_member_id.is_(None),
                        GithubWorkItem.launch_id.is_(None), GithubWorkItem.pr_number.is_(None),
                        GithubWorkItem.active_scope_revision == 0, GithubWorkItem.handoff_state.is_(None),
                        GithubWorkItem.retry_requested_at.is_(None), GithubWorkItem.escalation_reason.is_(None),
                        GithubWorkItem.retry_count == 0, ~exists(select(GithubApprovalRequest.id).where(
                            GithubApprovalRequest.work_item_id == item_id)),
                        GithubWorkItem.unstarted_attempt.is_not_distinct_from(item.unstarted_attempt),
                        GithubWorkItem.approval_round_count == item.approval_round_count,
                    )
                    await db.refresh(item)
                    current_workspace = await github_workspace_service.get_leased_workspace(db, item_id)
                    if current_workspace is not None:
                        await db.refresh(current_workspace)
                    if (hold_code() or reservation != reservation_of(item, current_workspace)
                            or item.dispatch_status != "dispatched" or item.first_brief_at is not None):
                        continue
                    if (not local_claim and current_workspace is not None and current_workspace.leased_at is not None
                            and datetime.utcnow() - current_workspace.leased_at < _START_RECOVERY_GRACE):
                        continue
                    attempt_state(item)  # a partially prepared attempt is unknown, and leaves its lease
                    if (evidence is None or classify_start(*evidence) != "not_started"
                            or not await db.scalar(select(GithubWorkItem.id).where(GithubWorkItem.id == item_id, *fences))
                            or current_workspace is not None and (
                                current_workspace.scope_id != scope_id or current_workspace.leased_at is None
                                or not current_workspace.lease_token
                                or current_workspace.leased_owner_pid is not None
                                or current_workspace.leased_owner_proc_start is not None
                                or current_workspace.lease_last_owner_contact_at is not None)):
                        logger.warning("unbriefed_claim_retained item_id=%s reason=unknown_start_evidence", item_id)
                        continue
                    if hold_code():
                        continue
                    handled.append(item_id)
                    if await release_unstarted(db, scope, replace(reservation, own_claim=True),
                            then=dict(dispatch_status="pending", pending_reason=None, status_note=None), only_if=fences):
                        _LOCAL_CLAIMS.pop((scope_id, item_id), None)
                except Exception as error:  # no failed read/write proves that the reservation can be released
                    await recover_session(db, error, discard=True)
                    logger.warning("unbriefed_claim_retained item_id=%s error_type=%s", item_id, type(error).__name__)
        return handled

    async def _escalate_label_removed(
        self, db: AsyncSession, item: GithubWorkItem, identity: tuple, label: str,
    ) -> None:
        note = (
            f"Required dispatch label `{label}` is absent "
            "or could not be verified while the item was pending. This poll "
            "did not acquire a workspace or launch an agent."
        )
        if any(getattr(item, marker) is not None for marker in _ATTEMPT_MARKERS):
            note += (
                " This item has prepared dispatch-attempt state, so its "
                "workspace may still be leased and its agent pane may still "
                "be live. Do NOT retry or release the workspace until the "
                "owner is confirmed stopped."
            )
        await self._escalate_current_item(db, item, identity, "dispatch_label_removed", note)

    async def _store_refusal(self, db: AsyncSession, waiting: WaitingItem, refusal: Awaitable[None]) -> None:
        """When it cannot be stored, the item stays as it is, and the others can start."""
        try:
            await refusal
        except GithubRateLimited:
            raise
        except Exception as error:  # noqa: BLE001 - only its type is logged
            await recover_session(db, error, discard=True)
            logger.warning("The refusal for issue %s of scope %s could not be stored: %s",
                           waiting.issue_number, waiting.scope[0], type(error).__name__)

    async def _refuse_start(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem, waiting: WaitingItem, check: StartCheck,
    ) -> None:
        """Write what the start check found. An item that has started keeps its reservation. Commits."""
        from app.services.dependency_gate import refuse_unstarted
        from app.services.dependency_hold_service import store_decision
        from app.services.github_coordination_service import hold_code
        from app.services.github_watcher_service import defer_milestone_exit

        await db.commit()  # close a WAL read snapshot before the conditional writes
        if hold_code():
            return
        identity = waiting.reservation.identity
        if not waiting.started:
            if not await refuse_unstarted(db, scope, waiting, check):
                await db.commit()
                return
            await db.refresh(item)
        elif check.outcome == "held":
            await store_decision(db, waiting, check.evaluation, source="start")
        elif check.outcome == "withdraw":
            await self._escalate_label_removed(db, item, identity, scope.dispatch_label)
        elif check.outcome == "unreadable":
            await self._update_current_item(db, item, identity, pending_reason="issue_unreadable")
        if check.outcome == "rerouted" and scope.preset_id not in check.route.teams:
            try:
                await defer_milestone_exit(db, scope, item, check.route.milestone, check.issue["updated_at"])
            except ValueError as error:
                await recover_session(db, error, discard=True)
        await db.commit()

    async def _wait_for_one_factory(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem, issue: dict, read_at: datetime,
    ) -> None:
        """The poll knows the labels, so no request is needed. An item that waits already does not look changed."""
        from app.services.dependency_gate import StartCheck
        from app.services.dependency_hold_service import waiting_item

        waiting = waiting_item(scope, item, await github_workspace_service.get_leased_workspace(db, item.id))
        if waiting.reserved or (item.owner_slot_id, item.pending_reason, item.status_note) != (
                None, OTHER_FACTORY_LABEL, OTHER_FACTORY_NOTE):
            check = StartCheck("other_factory", None, issue, None, read_at)
            await self._store_refusal(db, waiting, self._refuse_start(db, scope, item, waiting, check))

    async def dispatch_pending(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        preset_slots: list[AgentTeamSlot],
        client=None,
        classify=None,
        launcher=None,
        require_autonomy: bool = False,
        *, gate_round: GateRound,
    ) -> None:
        """Only issues admitted by the dependency gate in this round can start."""
        with ExitStack() as active:
            await self._dispatch_pending(db, scope, preset_slots, classify, launcher, require_autonomy,
                                         gate_round=gate_round, active=active)

    async def _dispatch_pending(
        self, db: AsyncSession, scope: TeamGithubScope, preset_slots: list[AgentTeamSlot],
        classify, launcher, require_autonomy: bool, *, gate_round: GateRound, active: ExitStack,
    ) -> None:
        """``gate_round``: only what the dependency gate let go in this round starts, and each issue is read again."""
        from app.services.dependency_hold_service import waiting_item

        launcher = launcher or agent_team_service.launch
        ready, polled = gate_round.ready, _what_is_polled(scope)
        issue_details_by_number = {**ready.confirmed, **ready.listed}
        issue_labels_by_number = {number: [label["name"] for label in issue["labels"]]
                                  for number, issue in issue_details_by_number.items()}
        slots_by_id = {slot.id: slot for slot in preset_slots}
        preset = await db.get(AgentTeamPreset, scope.preset_id)
        leader = next((slot for slot in preset_slots if preset and slot.id == preset.leader_slot_id and slot.enabled), None)
        if leader is not None:
            await github_workspace_service.reclaim_stale(db, scope)
            await self._advance_queued_handoffs(db, scope, require_autonomy=require_autonomy)
        # Before the pause and Leader checks: this only gives back, and those must not hide the reason.
        release_retried = await self._retry_failed_releases(db, scope)
        release_retried.extend(await self._recover_unbriefed_claims(db, scope))
        still_reserved = GithubWorkItem.pending_reason.is_not_distinct_from(WORKSPACE_NOT_RELEASED)
        pause = select(AgentTeamPreset.id).where(
            AgentTeamPreset.id == scope.preset_id, AgentTeamPreset.dispatch_paused.is_(True),
        )
        if await db.scalar(pause):
            await db.execute(update(GithubWorkItem).where(
                GithubWorkItem.scope_id == scope.id, GithubWorkItem.dispatch_status == "pending",
                GithubWorkItem.pending_reason.is_distinct_from("dispatch_paused"), ~still_reserved, pause.exists(),
            ).values(pending_reason="dispatch_paused", updated_at=datetime.utcnow()))
            await db.commit()
            return
        if leader is None:
            for item in (await db.execute(select(GithubWorkItem).where(
                GithubWorkItem.scope_id == scope.id,
                GithubWorkItem.dispatch_status == "pending", ~still_reserved,
                or_(GithubWorkItem.dependency_hold.is_(None),  # a held item looked changed in every poll (#3041)
                    GithubWorkItem.pending_reason.is_distinct_from("leader_unavailable")),
            ))).scalars().all():
                await self._update_current_item(db, item, _item_identity(item), pending_reason="leader_unavailable")
            await db.commit()
            return
        # Serialize this cache refresh with Factory difficulty writes using the repository lock.
        from app.services.github_watcher_service import _lock_repository

        if not await _lock_repository(db, scope):
            await db.rollback()
            return
        # The walk below does not see a held item, so the reason of an earlier poll goes away here.
        await db.execute(update(GithubWorkItem).where(
            GithubWorkItem.scope_id == scope.id, GithubWorkItem.dispatch_status == "pending",
            GithubWorkItem.pending_reason == "leader_unavailable", GithubWorkItem.dependency_hold.is_not(None),
        ).values(pending_reason=None, updated_at=datetime.utcnow()).execution_options(synchronize_session=False))
        pending = (
            await db.execute(
                select(GithubWorkItem).where(
                    GithubWorkItem.scope_id == scope.id,
                    GithubWorkItem.dispatch_status == "pending",
                    ~still_reserved, GithubWorkItem.id.not_in(release_retried), pending_dispatch_allowed(),
                    GithubWorkItem.dependency_checked_at >= ready.read_started_at,  # decided in this round
                ).order_by(GithubWorkItem.issue_number, GithubWorkItem.id)
                .execution_options(populate_existing=True)
            )
        ).scalars().all()

        # Another controller can have evaluated an issue that this round did not read. That is no removed label.
        pending = [item for item in pending if item.issue_number in issue_details_by_number]
        for item in pending:
            labels = issue_labels_by_number[item.issue_number]
            item.dispatch_priority = priority_from_labels(labels)
            observe_issue_difficulty(item, labels, read_started_at=ready.read_started_at)
        pending.sort(key=dispatch_order_key)
        await db.commit()
        if not pending:
            return

        # #1081: owner slots a higher-ranked item found busy in this poll. A slot that frees during the walk goes to
        # the top-ranked waiting item on the next poll, not to whichever item is checked next.
        from app.services.github_watcher_service import (
            defer_milestone_exit, milestone_predecessor, milestone_routes, milestone_title,
        )

        milestone = preset.backlog_milestone if preset else None
        if milestone and list((await milestone_routes(db, scope)).values()).count(milestone) > 1:
            return
        busy_slots: set[int] = set()
        session_notes: dict[int, str | None] = {}
        for item in pending:
            active.close()
            # A discovery failure or lost pane stays unsafe for this poll.
            # Recheck previously clear slots for each later item.
            session_notes = {slot_id: note for slot_id, note in session_notes.items() if note is not None}
            pending_identity = _item_identity(item)
            issue_labels = issue_labels_by_number[item.issue_number]
            details = issue_details_by_number[item.issue_number]
            if milestone:
                observed_milestone = milestone_title(details)
                if observed_milestone != milestone:
                    try:
                        await defer_milestone_exit(db, scope, item, observed_milestone, details.get("updated_at"))
                    except ValueError as exc:
                        if str(exc) != "item_not_stopped":
                            await db.rollback()
                            for loaded in (scope, preset, *preset_slots, *pending):
                                await db.refresh(loaded)
                    continue
            if item.first_brief_at is not None and not has_ready_label(issue_labels, scope.dispatch_label):
                await self._escalate_label_removed(db, item, pending_identity, scope.dispatch_label)
                await db.commit()
                continue
            if item.first_brief_at is None and has_other_ready_label(scope, issue_labels):
                await self._wait_for_one_factory(db, scope, item, details, ready.read_started_at)
                continue
            if item.status_note == OTHER_FACTORY_NOTE:
                await self._update_current_item(db, item, pending_identity, pending_reason=None, status_note=None)
                await db.commit()
            host_reason = self._host_wait_reason()
            if host_reason is not None and not await self._assignment_stored(db, item, pending_identity):
                waiting = waiting_item(scope, item, await github_workspace_service.get_leased_workspace(db, item.id))
                await self._store_refusal(db, waiting, self._refuse_host_start(
                    db, scope, item, replace(waiting.reservation, identity=pending_identity), host_reason))
                continue
            if item.status_note == RESTORING_HOST_HOLDS_NOTE:
                await self._update_current_item(db, item, pending_identity, pending_reason=None, status_note=None)
                await db.commit()
            try:
                state = attempt_state(item)
            except PartiallyPreparedAttempt as exc:
                await self._escalate_current_item(db, item, pending_identity, "plan_blocked", exc.detail)
                await db.commit()
                continue
            if state is AttemptState.PREPARED:
                prepared = prepared_attempt_from_row(item)
                owner_slot_id = prepared.owner_slot_id
                method = prepared.routing_method
                owner_slot = slots_by_id.get(owner_slot_id)
                if owner_slot is None or not owner_slot.enabled:
                    await self._escalate_prepared_owner_unavailable(
                        db, item, owner_slot
                    )
                    continue
            else:
                owner_slot_id, method = await self.route_item(
                    db, item, preset_slots, issue_labels, classify=classify,
                    leader_slot_id=preset.leader_slot_id if preset else None,
                    busy_slots=busy_slots, session_notes=session_notes, reviewers=reviewer_roles(scope),
                )
                if owner_slot_id is not None and item.pending_reason == "no_eligible_owner":
                    # The note says what was missing. Every wait below has its own reason.
                    await self._update_current_item(db, item, pending_identity, pending_reason=None, status_note=None)
                    await db.commit()
            if owner_slot_id is None:
                if method == "difficulty_above_tier":
                    await self._update_current_item(
                        db, item, pending_identity, pending_reason="difficulty_above_tier",
                        status_note=DIFFICULTY_ABOVE_TIER_NOTE,
                    )
                else:
                    await self._update_current_item(
                        db, item, pending_identity, pending_reason="no_eligible_owner",
                        status_note=_no_owner_note(
                            preset_slots, preset.leader_slot_id if preset else None, reviewer_roles(scope)),
                    )
                await db.commit()
                continue
            # A prepared attempt may itself be what holds the slot, so it is never locked out of it.
            if owner_slot_id in busy_slots and state is not AttemptState.PREPARED:
                await self._update_current_item(
                    db, item, pending_identity, owner_slot_id=owner_slot_id, routing_method=method,
                    pending_reason="queued_slot_busy",
                )
                await db.commit()
                continue
            owner_slot = slots_by_id.get(owner_slot_id)
            if owner_slot_id not in session_notes:
                session_notes[owner_slot_id] = await self._session_ambiguity_note(db, owner_slot_id)
            ambiguity_note = session_notes[owner_slot_id]
            if ambiguity_note is not None:
                await self._update_current_item(
                    db, item, pending_identity, owner_slot_id=owner_slot_id, routing_method=method,
                    pending_reason="queued_ambiguous_sessions", status_note=ambiguity_note,
                )
                await db.commit()
                continue
            from app.services.dependency_gate import check_start, check_workspace

            # GitHub is asked only about an item that can start now. The claim looks at both again.
            if await self.slot_is_busy(db, owner_slot_id, exclude_item_id=item.id):
                busy_slots.add(owner_slot_id)
                await self._update_current_item(
                    db, item, pending_identity, owner_slot_id=owner_slot_id, routing_method=method,
                    pending_reason="queued_slot_busy",
                )
                await db.commit()
                continue
            if await self.scope_active_count(
                    db, scope.id, exclude_item_id=item.id) >= scope.max_concurrent_dispatched:
                if item.pending_reason != "queued_repo_cap":  # it must not look changed in every poll
                    await self._update_current_item(db, item, pending_identity, pending_reason="queued_repo_cap")
                await db.commit()
                continue
            waiting = waiting_item(scope, item, await github_workspace_service.get_leased_workspace(db, item.id))
            check = await check_start(
                db, scope, gate_round, item, owner_slot_id=owner_slot_id, routing_method=method,
                slots=preset_slots, leader_slot_id=preset.leader_slot_id if preset else None,
            )
            await db.refresh(scope)
            if _what_is_polled(scope) != polled:
                return  # the answer can be about an issue of another repository
            if check.outcome != "start":
                await self._store_refusal(db, waiting, self._refuse_start(db, scope, item, waiting, check))
                continue
            if ((host_reason := self._host_wait_reason()) is not None
                    and not await self._assignment_stored(db, item, waiting.reservation.identity)):
                await self._store_refusal(db, waiting, self._refuse_host_start(
                    db, scope, item, waiting.reservation, host_reason))
                continue
            issue_details_by_number[item.issue_number] = check.issue  # for the brief
            # Claim before acquire/reset/configure. A second invocation cannot
            # reset a workspace already used by a committed start intent.
            if not active.enter_context(_exclusive_start(item.id)):
                continue
            if not await self._claim_dispatch_start(
                db, scope, item, owner_slot_id=owner_slot_id,
                routing_method=method, require_autonomy=require_autonomy, checked=waiting,
            ):
                if item.pending_reason == "queued_slot_busy":
                    busy_slots.add(owner_slot_id)
                continue
            start_identity = _item_identity(item)
            item_id = item.id
            try:
                workspace = await github_workspace_service.acquire(db, scope, item)
            except asyncio.CancelledError:
                if github_workspace_service.group_access_state(item_id) in ("absent", "unknown"):
                    _quarantine_start_effects(item_id)
                raise
            if workspace is None:
                from app.services.github_workspace_readiness import explain_workspace_wait

                skipped_primary = await github_workspace_service.skipped_primary_count(
                    db, scope.id
                )
                status_note = (
                    f"No dispatch worktree is available; skipped {skipped_primary} "
                    "dispatchable primary workspace(s)."
                    if skipped_primary
                    else item.status_note
                )
                await self._update_current_item(
                    db, item, start_identity, dispatch_status="pending", pending_reason="queued_no_workspace",
                    status_note=status_note, workspace_wait_reason=await explain_workspace_wait(db, scope),
                )
                await db.commit()
                continue
            try:
                auth_mode = await self._resolve_scope_auth_mode(db, scope)
                if auth_mode == "app":
                    await github_workspace_service.validate_app_remote(scope, workspace)
                if owner_slot is None:
                    raise GithubWorkspaceConfigError(
                        f"Owner slot {owner_slot_id} is unavailable"
                    )
                await github_workspace_service.configure_dispatch_worktree(
                    workspace,
                    display_name=owner_slot.display_name,
                    slot_id=owner_slot.id,
                    app_mode=auth_mode == "app",
                )
                attempt_base_ref = (
                    await github_workspace_service.resolve_attempt_base_ref(
                        scope,
                        workspace,
                    )
                )
            except GithubWorkspaceRemoteError as exc:
                workspace.enabled = False
                workspace.provision_error = str(exc)
                workspace.updated_at = datetime.utcnow()
                await db.commit()
                await self._release_auth_refusal(db, scope, item, workspace, str(exc), start_identity=start_identity)
                continue
            except GithubAuthModeUnresolved as exc:
                await self._release_auth_refusal(db, scope, item, workspace, str(exc), start_identity=start_identity)
                continue
            except GithubWorkspaceConfigError as exc:
                await self._release_auth_refusal(
                    db,
                    scope,
                    item,
                    workspace,
                    str(exc),
                    keep_lease=exc.restoration_failed,
                    start_identity=start_identity,
                )
                continue
            await db.refresh(item)
            if _item_identity(item) != start_identity:
                await db.commit()
                continue
            refused = await check_workspace(
                scope.id, item, check.evaluation, workspace, item.dispatch_base_ref or attempt_base_ref)
            if refused is not None:
                await self._store_refusal(db, waiting, self._refuse_brief(
                    db, scope, item, start_identity, refused, checked=waiting))
                continue
            attempt = await self.prepare_attempt(
                db,
                item,
                owner_slot_id=owner_slot_id,
                routing_method=method,
                base_ref=attempt_base_ref,
                expected_identity=start_identity,
            )
            if attempt is None:
                continue
            prepared_identity = _item_identity(item)
            acquisition = (workspace.id, workspace.leased_item_id, workspace.leased_at, workspace.lease_token)
            try:
                leader = self._leader_slot(preset_slots, preset.leader_slot_id if preset else None)
                from app.models.database import MailExternalActor
                from app.services.agent_team_supervisor_service import supervisor_address
                try:
                    leader_member = await self._slot_member(db, leader.id) if leader is not None else None
                    supervisor = await db.get(MailExternalActor, preset.supervisor_actor_id) \
                        if preset is not None and preset.supervisor_actor_id is not None else None
                    predecessor = await milestone_predecessor(db, scope, item)
                except SQLAlchemyError as error:
                    await recover_session(db, error, discard=True)
                    await self._require_stored_assignment(db, item, prepared_identity, error)
                    raise  # An earlier call stored the Mail: the item is started and keeps its lease.
                brief = self._dispatch_brief(
                    item,
                    scope,
                    workspace,
                    owner_slot_id=attempt.owner_slot_id,
                    preset_slots=preset_slots,
                    leader_slot_id=preset.leader_slot_id if preset else None,
                    leader_member=leader_member,
                    supervisor=supervisor_address(supervisor),
                    issue_details=issue_details_by_number.get(item.issue_number),
                    previous_milestone_item=predecessor,
                )
                # Without a stored Mail nothing is launched: it raises BriefNotStored.
                await self.store_assignment(
                    db,
                    item,
                    identity=prepared_identity,
                    preset_slots=preset_slots,
                    owner_slot_id=attempt.owner_slot_id,
                    brief=brief,
                    start=CheckedStart(check, polled, scope.preset_id, acquisition, require_autonomy,
                                       waiting.reservation.mark_event_id),
                )
                if item.first_brief_at is not None:
                    _LOCAL_CLAIMS.pop((scope.id, item.id), None)
                if not await self._start_remains_current(
                    db, scope, item, prepared_identity, workspace, acquisition,
                    require_autonomy=require_autonomy,
                ):
                    # The brief can already have reached an existing harness.
                    # Keep its start/lease and any cancellation. Do not replay it.
                    continue
                result = await launcher(
                    db,
                    scope.preset_id,
                    AgentTeamLaunchRequest(
                        slot_ids=[attempt.owner_slot_id],
                        reuse_existing=True,
                        skip_plan_confirmation=True,
                        repo_path_override=workspace.path,
                        slot_prompt_overrides={attempt.owner_slot_id: brief},
                    ),
                )
            except StartRefused as refusal:
                if refusal.host_reason is not None:
                    reservation = replace(waiting.reservation, identity=prepared_identity, owner_slot_id=attempt.owner_slot_id,
                                          acquisition=(acquisition[0], *acquisition[2:]), own_claim=True)
                    await self._store_refusal(db, waiting, self._refuse_host_start(
                        db, scope, item, reservation, refusal.host_reason))
                else:
                    await self._store_refusal(
                        db, waiting, self._refuse_brief(db, scope, item, prepared_identity, refusal.evaluation))
                continue
            except (BriefNotStored, ValueError) as error:
                if isinstance(error, BriefNotStored) and item.first_brief_at is None:
                    from app.services.unstarted_release import Reservation, release_unstarted

                    await release_unstarted(db, scope, Reservation(
                        item_id=item.id, identity=prepared_identity, owner_slot_id=attempt.owner_slot_id,
                        mark_event_id=(item.attention_disposition or {}).get("audit_event_id"),
                        acquisition=(acquisition[0], *acquisition[2:]), own_claim=True,
                    ), then=dict(dispatch_status="pending", pending_reason="brief_not_stored"))
                    continue
                if isinstance(error, BriefNotStored):  # a retry of started work keeps its attempt
                    current = await self._update_current_item(
                        db, item, prepared_identity, dispatch_status="pending", pending_reason="brief_not_stored",
                    )
                else:
                    current = await self._escalate_current_item(db, item, prepared_identity, "plan_blocked")
                if current:
                    note = None
                    try:
                        await github_workspace_service.force_release_acquisition(
                            db, actor_kind="scheduler", actor_scheduler="github_dispatch_scheduler",
                            workspace_id=acquisition[0], scope_id=scope.id, item_id=item.id,
                            expected_leased_at=acquisition[2], lease_token=acquisition[3],
                        )
                    except GithubWorkspaceCredentialRevokeError as exc:
                        note = str(exc)
                    # A release that was refused rolled back and expired every loaded row. The next item needs them.
                    await recover_session(db, error, discard=True)
                    item.status_note = note or item.status_note
                await db.commit()
                continue
            except Exception as error:
                await recover_session(db, error)
                await self._escalate_current_item(db, item, prepared_identity, "launch_outcome_unknown")
                await db.commit()
                raise
            launch_item = next(iter(getattr(result, "items", []) or []), None)
            launch_status = getattr(launch_item, "status", None)
            tmux_target = getattr(launch_item, "tmux_target", None)
            if getattr(launch_item, "block_code", None) == LAUNCH_OUTCOME_UNKNOWN:
                # The session can be running in this workspace. Keep the lease, as for a launcher that raised.
                await self._escalate_current_item(
                    db, item, prepared_identity, "launch_outcome_unknown",
                    f"{launch_item.error} Check it before you release the workspace.",
                    launch_id=getattr(result, "launch_id", None),
                )
                continue
            failed = launch_status in _LAUNCH_FAILED_STATUSES
            values = dict(launch_id=getattr(result, "launch_id", None),
                          dispatch_status="failed" if failed else "dispatched", pending_reason=None)
            if not failed:
                values["dispatched_at"] = datetime.utcnow()
                if state is AttemptState.UNPREPARED and method in ("label", NO_AREA_LABELS):
                    values["status_note"] = (
                        f"Routed to {owner_slot.display_name} (slot {owner_slot_id}), " + (
                            "the first available slot matching an area label." if method == "label" else
                            "the first available builder. The team has no area labels.")
                    )
            if not await self._update_current_item(db, item, prepared_identity, **values):
                # A launch can finish after an operator cancels its start.
                # Keep that cancellation and its retained acquisition.
                continue
            if failed:
                await observe_work_lifecycle(
                    db, item=item, from_status=None, to_status="failed",
                    source="github_dispatch_service.launch")
                if tmux_target is None:
                    try:
                        await github_workspace_service.force_release_acquisition(
                            db, actor_kind="scheduler", actor_scheduler="github_dispatch_scheduler",
                            workspace_id=acquisition[0], scope_id=scope.id, item_id=item.id,
                            expected_leased_at=acquisition[2], lease_token=acquisition[3],
                        )
                    except GithubWorkspaceCredentialRevokeError as exc:
                        item.status_note = str(exc)
            else:
                await observe_work_lifecycle(
                    db, item=item, from_status=None, to_status="dispatched",
                    source="github_dispatch_service.launch")
                pane_pid = getattr(launch_item, "pane_pid", None) or self._resolve_pane_pid(
                    tmux_target
                )
                if pane_pid is not None:
                    try:
                        proc_start = github_workspace_service._read_proc_start(pane_pid)
                    except OSError:
                        proc_start = None
                    if proc_start is not None:
                        await db.execute(update(GithubWorkspace).where(
                            GithubWorkspace.id == acquisition[0],
                            GithubWorkspace.scope_id == scope.id,
                            GithubWorkspace.leased_item_id == item.id,
                            GithubWorkspace.leased_at == acquisition[2],
                            GithubWorkspace.lease_token == acquisition[3],
                        ).values(leased_owner_pid=pane_pid, leased_owner_proc_start=proc_start,
                                 updated_at=datetime.utcnow()).execution_options(synchronize_session=False))
                        await db.refresh(workspace)
                    else:
                        logger.warning(
                            "captured pane pid %s for item %s but could not read "
                            "its start time; lease will not be auto-reclaimable",
                            pane_pid,
                            item.id,
                        )
            item.pending_reason = None
            item.updated_at = datetime.utcnow()
            await db.commit()

    def _dispatch_brief(
        self,
        item: GithubWorkItem,
        scope: TeamGithubScope,
        workspace: GithubWorkspace,
        *,
        owner_slot_id: int,
        preset_slots: list[AgentTeamSlot],
        leader_slot_id: int | None = None,
        leader_member: MailTeamMember | None = None,
        supervisor: dict | None = None,
        issue_details: dict | None = None,
        previous_milestone_item: tuple[int, str | None] | None = None,
    ) -> str:
        leader = self._leader_slot(preset_slots, leader_slot_id)
        owner = next((slot for slot in preset_slots if slot.id == owner_slot_id), None)
        issue_body = (issue_details or {}).get("body") or ""
        labels = [
            label["name"]
            for label in (issue_details or {}).get("labels", [])
            if isinstance(label, dict) and "name" in label
        ]
        body = issue_body.strip() or "(No issue body provided.)"
        if len(body) > 12000:
            body = f"{body[:12000]}\n\n[Issue body truncated by Albiex Synth City.]"

        lines = [
            "You are handling an autonomous GitHub dispatch from Albiex Synth City.",
            "",
            f"- Work item ID: {item.id}",
            f"- Repo: {scope.repo_owner}/{scope.repo_name}",
            f"- Workspace: {workspace.path}",
            "- This workspace is leased exclusively to this work item. No other "
            "dispatched agent will be working in it.",
            f"- Issue: #{item.issue_number} — {item.issue_title}",
            f"- Issue URL: {item.issue_url}",
            f"- Pipeline: {item.issue_type}",
            f"- Owner slot: {owner.display_name if owner else owner_slot_id}",
        ]
        if previous_milestone_item is not None:
            prior_id, prior_branch = previous_milestone_item
            branch = f"`{prior_branch}`" if prior_branch else "no recorded branch"
            lines.append(f"- Previous milestone work item {prior_id}, branch {branch}.")
        if workspace.kind == "worktree":
            lines.extend(
                [
                    "- It is a git worktree on a detached HEAD at "
                    f"{item.dispatch_base_ref}. "
                    "Create the assigned branch before committing.",
                    f"- Assigned branch: `{item.dispatch_head_ref}`. Run "
                    f"`git switch -c {item.dispatch_head_ref}` and do not rename or "
                    "recompose it.",
                    "- Do NOT create, move or remove git worktrees yourself. Albiex Synth City "
                    "provisions the workspace; you work inside the one you were given.",
                    "- Do NOT work in any other checkout of this repository.",
                ]
            )
        else:
            lines.extend(
                [
                    "- This is a shared human checkout, not an Albiex Synth City-managed worktree. Its "
                    "current branch is not Albiex Synth City's to change; confirm with the team leader "
                    "before switching branches.",
                    "- Do NOT work in any other checkout of this repository.",
                ]
            )
        if leader is not None:
            if leader_member is not None:
                lines.append(
                    "- Team leader / approver: "
                    f"{leader.display_name} (Agent Mail member_id={leader_member.id})"
                )
            else:
                lines.append(f"- Team leader / approver: {leader.display_name}")
                lines.append(
                    "- The Leader Agent Mail member is not registered yet. The approval "
                    "request route derives the current designated Leader server-side; "
                    "do not guess or supply a member id."
                )
        if supervisor is not None:
            lines.extend([
                f"- Supervisor address: {supervisor['address']} (actor_id={supervisor['actor_id']}).",
                "- Use synth_city_send_message with to_supervisor_actor_id for the current bound Supervisor.",
                "- Escalate to the Leader first. Then contact the Supervisor.",
                "- Retained operator decisions require the current operator-action record.",
                "- Supervisor binding and check-ins grant no approval, retry, lease or merge authority.",
            ])
        if labels:
            lines.append(f"- Labels: {', '.join(labels)}")
        lines.extend(["", "Issue body:", body, "", "Required status reporting:"])
        lines.append(
            f"- When triaging, call `synth_city_report_dispatch_status(work_item_id={item.id}, "
            f"status=\"triaging\", lease_token=\"{workspace.lease_token}\", note=\"...\")`."
        )
        if scope.github_auth_mode == "app":
            lines.extend(
                [
                    "- Albiex Synth City opens the pull request with its GitHub App identity; "
                    "do not create the PR yourself.",
                    f"- Add commit trailers `Synth-City-Agent-Slot: {owner_slot_id} "
                    f"({owner.display_name if owner else owner_slot_id})` and "
                    f"`Synth-City-Work-Item: {item.id}`.",
                    f"- Push the exact assigned branch with `git push -u origin "
                    f"{item.dispatch_head_ref}`.",
                    f"- After the push, call `synth_city_report_dispatch_status(work_item_id={item.id}, "
                    f"status=\"pr_ready\", lease_token=\"{workspace.lease_token}\", "
                    f"head_ref=\"{item.dispatch_head_ref}\")`. Albiex Synth City creates the initial PR title and body.",
                ]
            )
        else:
            lines.append(
                f"- When you open a PR, call `synth_city_report_dispatch_status(work_item_id={item.id}, "
                f"status=\"pr_opened\", lease_token=\"{workspace.lease_token}\", "
                "pr_number=<PR number>)`."
            )
        lines.extend(
            [
                f"- If blocked, call `synth_city_report_dispatch_status(work_item_id={item.id}, "
                f"status=\"blocked\", lease_token=\"{workspace.lease_token}\", note=\"...\")`.",
                f"- Once the item reaches a terminal state, commit and push all work, then call "
                f"`synth_city_report_dispatch_status(work_item_id={item.id}, "
                f"status=\"workspace_released\", lease_token=\"{workspace.lease_token}\")`.",
            ]
        )
        if item.issue_type == "design":
            lines.extend(
                [
                    "",
                    "Design pipeline instructions:",
                    "- Treat this as a design/documentation task.",
                    "- Prepare a human-reviewed PR; do not rely on CI or auto-merge.",
                    self._leader_ack_instruction(
                        leader,
                        leader_member,
                        before="opening the PR",
                        item=item,
                    ),
                ]
            )
        else:
            lines.extend(
                [
                    "",
                    "Code pipeline instructions:",
                    "- Triage this issue and prepare a short implementation plan.",
                    self._leader_ack_instruction(
                        leader,
                        leader_member,
                        before="starting implementation",
                        item=item,
                    ),
                    "- Use `synth_city_request_context` when you need an explicit answer from the leader/approver.",
                ]
            )
            if scope.github_auth_mode == "app":
                lines.extend(
                    [
                        "- Keep the change inside the issue scope and run the issue's "
                        "requested local verification commands.",
                        "- Push the assigned branch and report `pr_ready`; Albiex Synth City "
                        "creates the draft PR and starts CI verification.",
                    ]
                )
            else:
                lines.extend(
                    [
                        "- Keep the change inside the issue scope, run the issue's "
                        "requested local verification commands, then open a draft PR.",
                        "- After opening the draft PR, report `pr_opened` with the PR "
                        "number and wait for CI verification.",
                    ]
                )
                if scope.merge_policy == "auto":
                    lines.append(f"- Include `Closes #{item.issue_number}` in the pull request description.")
            lines.extend(self._build_instructions(item, scope))
        from app.services.factory_delivery_policy import effective_policy, policy_guidance
        lines.extend(["", policy_guidance(effective_policy(item, scope), item.delivery_policy_revision)])
        language_enabled = owner is None or owner.controlled_language_enabled is not False
        lines.extend(["", team_communication_guidance(language_enabled)])
        return "\n".join(lines)

    async def _escalate_prepared_owner_unavailable(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        owner_slot: AgentTeamSlot | None,
    ) -> None:
        if not await self._update_current_item(db, item, _item_identity(item)):
            return
        if owner_slot is None:
            condition = "is no longer part of this preset"
        else:
            condition = "is disabled"
        note = (
            f"Prepared owner slot {item.owner_slot_id} {condition}. The preserved "
            f"attempt uses head {item.dispatch_head_ref} at approval round "
            f"{item.approval_round_count}. Do not retry or recreate this attempt. "
            "An operator must use the resume-attempt route after resolving or "
            "reassigning the owner."
        )
        await self.escalate(
            db,
            item,
            "prepared_owner_unavailable",
            note,
        )
        await db.commit()

    async def resume_prepared_attempt(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        scope: TeamGithubScope,
        preset_slots: list[AgentTeamSlot],
        *,
        reassign_to_slot_id: int | None,
        actor: dict | None = None,
    ) -> None:
        await db.refresh(item, with_for_update=True)
        if disposition_kind(item.dispatch_status, item.attention_disposition) == "split":
            raise ResumeAttemptError("work_item_split", "A split parent cannot resume a prepared attempt")
        if (
            item.dispatch_status != "escalated"
            or item.escalation_reason != "prepared_owner_unavailable"
        ):
            raise ResumeAttemptError(
                "not_a_resumable_attempt",
                "Only a prepared_owner_unavailable attempt can be resumed",
            )
        try:
            prepared = prepared_attempt_from_row(item)
        except PartiallyPreparedAttempt as exc:
            raise ResumeAttemptError("not_a_resumable_attempt", exc.detail) from exc

        slots_by_id = {
            slot.id: slot
            for slot in preset_slots
            if slot.preset_id == scope.preset_id
        }
        effective_owner_id = (
            reassign_to_slot_id
            if reassign_to_slot_id is not None
            else prepared.owner_slot_id
        )
        effective_owner = slots_by_id.get(effective_owner_id)
        if reassign_to_slot_id is not None and (
            effective_owner is None or not effective_owner.enabled
        ):
            raise ResumeAttemptError(
                "invalid_resume_target",
                "The requested resume target is missing, disabled, or outside the preset",
            )
        if effective_owner is None or not effective_owner.enabled:
            raise ResumeAttemptError(
                "owner_still_unavailable",
                "The prepared owner is still unavailable",
            )

        reassigned = effective_owner_id != prepared.owner_slot_id
        if reassigned:
            workspace = (
                await db.execute(
                    select(GithubWorkspace).where(
                        GithubWorkspace.leased_item_id == item.id
                    )
                )
            ).scalar_one_or_none()
            if (
                workspace is None
                or workspace.leased_owner_pid is None
                or workspace.leased_owner_proc_start is None
            ):
                raise ResumeAttemptError(
                    "previous_owner_liveness_unknown",
                    "The previous owner's pane identity cannot be resolved safely",
                )
            binding = (
                await db.execute(
                    select(AgentPaneBinding).where(
                        AgentPaneBinding.pane_pid == workspace.leased_owner_pid,
                        AgentPaneBinding.pane_proc_start
                        == workspace.leased_owner_proc_start,
                    )
                )
            ).scalar_one_or_none()
            if binding is None or binding.slot_id is None:
                raise ResumeAttemptError(
                    "previous_owner_liveness_unknown",
                    "The previous owner's pane identity cannot be resolved safely",
                )
            if (
                binding.slot_id != effective_owner_id
                and github_workspace_service._owner_process_is_alive(workspace)
            ):
                raise ResumeAttemptError(
                    "previous_owner_still_alive",
                    "The previous owner process is still alive",
                )

        item.dispatch_status = "pending"
        item.attention_disposition = None
        item.dependency_hold = item.dependency_checked_at = None  # what a poll found out about the mark
        item.escalation_reason = None
        item.pending_reason = None
        if reassigned:
            item.owner_slot_id = effective_owner_id
            item.routing_method = "operator_resume"
        item.updated_at = datetime.utcnow()
        # A06/A08: the resume event commits in the same transaction as the
        # resume. An audit-write failure rolls back the resume.
        from app.services import factory_audit_service as _audit
        await _audit.record_event(
            db,
            event_kind="prepared_attempt_resume",
            source="github_dispatch_service.resume_prepared_attempt",
            occurred_at=datetime.utcnow(),
            actor=actor or _audit.derive_actor(actor_kind="operator"),
            item_id=item.id,
            after_values={"dispatch_status": item.dispatch_status,
                          "owner_slot_id": item.owner_slot_id},
            action_outcome="applied",
            sanitized_reason="prepared attempt resumed",
            correlation_id=f"prepared-resume:{item.id}:{item.updated_at.isoformat()}",
        )
        await db.commit()

    def _build_instructions(
        self,
        item: GithubWorkItem,
        scope: TeamGithubScope,
    ) -> list[str]:
        instructions: list[str] = []
        try:
            if scope.build_command_hint:
                if scope.builds_out_of_tree:
                    build_dir = (scope.build_dir_template or "build").format(
                        issue_number=item.issue_number
                    )
                    command = scope.build_command_hint.format(
                        build_dir=build_dir,
                        parallelism=scope.max_build_parallelism,
                    )
                    instructions.extend(
                        [
                            f"- Build directory: {build_dir}",
                            f"- Build command: `{command}`",
                        ]
                    )
                else:
                    command = scope.build_command_hint.format(
                        build_dir="",
                        parallelism=scope.max_build_parallelism,
                    )
                    instructions.extend(
                        [
                            f"- Build command: `{command}`",
                            "- Only one build may run in this workspace at a time; this "
                            "project's build system does not support out-of-tree builds.",
                        ]
                    )
        except (KeyError, IndexError, ValueError):
            logger.exception(
                "Invalid build template for GitHub scope %s; omitting build hints",
                scope.id,
            )
        if scope.max_build_parallelism:
            instructions.append(
                f"- Cap build parallelism at -j{scope.max_build_parallelism}. "
                "Higher values have OOM-killed this host."
            )
        return instructions

    def _leader_slot(
        self, preset_slots: list[AgentTeamSlot], leader_slot_id: int | None = None
    ) -> AgentTeamSlot | None:
        return next(
            (slot for slot in preset_slots if slot.id == leader_slot_id and slot.enabled),
            None,
        )

    @staticmethod
    def review_rework_guidance(item: GithubWorkItem | None = None) -> str:
        """Explain the review loop without issuing or extending approval."""
        if item is not None and getattr(item, "dispatch_status", None) not in {
            "pending", "dispatched", "verifying", "ready_for_review",
            "awaiting_human_review",
        }:
            return (
                "This attempt is stopped, terminal or in an unrecognized state. "
                "Do not make ordinary review corrections under its old approval "
                "or lease. Escalated attempts require supported recovery; terminal "
                "attempts require a separately authorized new attempt. An ended "
                "revision's prohibited actions no longer apply. Releasing a merged "
                "item's workspace is never prohibited. This guidance does not grant "
                "approval or retry authority. Respect operator pauses and safety holds."
            )
        if item is not None and (
            item.active_scope_revision > 0 or item.attempt_phase != "implementation"
        ):
            return (
                "This attempt uses a scoped or diagnostic continuation. Follow its "
                "current approved revision, paths, commands and finite budgets. A "
                "completed revision does not authorize another head. For a healthy "
                "attempt, request a fresh scope amendment and acknowledge its "
                "approval before editing, even within the prior paths. Escalated "
                "attempts follow supported recovery. A revision's "
                "prohibited actions apply only while it is active or submitted. This "
                "guidance does not grant approval. Respect operator pauses and safety holds."
            )
        return (
            "ORDINARY PR REVIEW CORRECTIONS: For an initial implementation attempt "
            "(active_scope_revision=0) that is nonterminal and not escalated, "
            "changes within the still-approved initial "
            "plan continue on the same issue branch and PR. Before working, reconcile "
            "the current owner binding, dispatch nonce, workspace lease, normalized "
            "plan approval and owner acknowledgement; stop if any is stale, revoked "
            "or missing, or an operator pause or safety hold is active. "
            "ready_for_review records CI readiness, not completion of the approved "
            "plan. continuation_disabled applies to escalated recovery and does not "
            "by itself revoke an initial plan. Do not manufacture an escalation, "
            "request a recovery continuation, change policy or reset/release the "
            "attempt merely to fix in-scope review findings. Scope expansion needs "
            "a supported new approval; this guidance is not approval. Push normally "
            "to the existing PR, send its new full SHA to the independent reviewer, "
            "and require fresh review and hosted CI for that SHA. Do not submit "
            "a second PR-open report for an already tracked PR. Preserve the "
            "configured merge policy."
        )

    def _leader_ack_instruction(
        self,
        leader: AgentTeamSlot | None,
        leader_member: MailTeamMember | None,
        *,
        before: str,
        item: GithubWorkItem | None = None,
    ) -> str:
        linkage = ""
        if item is not None:
            linkage = (
                f" with work_item_id={item.id} and dispatch_nonce="
                f'"{item.dispatch_nonce}"'
            )
        report = (
            " Approval exists only when the designated leader calls "
            f"`synth_city_approve_work_item`{linkage} for the current round. A prose "
            "reply is not approval, and self-approval is refused. After approval, "
            "call `synth_city_report_dispatch_status(status=\"ack_received\")` before "
            f"{before}. A rejection opens the next round automatically; revise the "
            "plan and call `synth_city_request_work_item_approval` again with the same work "
            "item and nonce. Do not report `revision_requested`."
            " Bound Leader activity can extend a pending request to a finite maximum. "
            "A reminder does not interrupt a running turn, and activity does not approve work."
        )
        if item is not None and item.issue_type == "code":
            report += "\n\n" + self.review_rework_guidance(item)
        if leader_member is not None:
            return (
                "- Submit the short plan for Leader approval using "
                f"`synth_city_request_work_item_approval(work_item_id="
                f"{item.id if item is not None else '<id>'}, dispatch_nonce=\""
                f"{item.dispatch_nonce if item is not None else '<nonce>'}\", ...)`, "
                f"then wait for the explicit decision before {before}." + report
            )
        if leader is not None:
            return (
                "- Submit the short plan with `synth_city_request_work_item_approval` and wait "
                f"for an explicit decision before {before}."
                + report
            )
        return (
            "- Submit the short plan with `synth_city_request_work_item_approval` and wait for "
            f"an explicit decision before {before}; if no leader is registered, report blocked."
            + report
        )

    def _leader_unblock_instructions(self) -> str:
        return (
            "DEPENDENCIES:\n"
            "- The factory reads GitHub's 'blocked by' links and starts each item when its blockers are done.\n"
            "- Do not keep a list, and do not retry an item because a blocker closed, unless its reason says that "
            "it can be retried.\n"
            "- To change an order, ask for the link to be changed on GitHub.\n"
            "- Reasons are in `synth_city_list_work_items` and the backlog coordination read."
            "\n\nPR REVIEW LOOP (leader duty):\n"
            "- Route independent review findings back to the current owner and "
            "reconcile whether they fit the approved plan before requesting "
            "recovery authority.\n- " + self.review_rework_guidance() + "\n"
            "- After a scoped implementation revision is settled, route further "
            "source corrections through a fresh healthy scope amendment and owner "
            "acknowledgement, even within the previous paths. A changed head on the "
            "settled revision returns settled_head_amendment_required from the "
            "reviewer assignment tool.\n"
            "- Track review disposition by full PR head SHA. A changed head needs "
            "fresh independent review and CI; an older acceptance or ready state "
            "does not accept it."
            "\n- When assigning independent review, register the reviewer with "
            "synth_city_watch_required_checks(work_item_id, dispatch_nonce, scope_revision, "
            "head_sha=<full current SHA>, reviewer_member_id=<current team reviewer>). "
            "Register again for each changed head; pass null to clear the assignment. "
            "Albiex Synth City schedules deduplicated completion Mail and session wakes. "
            "Read the current check view if a wake is unconfirmed; arrange the next actor. "
            "A watch grants no acceptance or merge authority."
            "\n\nUNFINISHED OWNER WORK (leader duty):\n"
            "- Record the remaining authorized task and its next trigger before ending your turn. "
            "When backlog coordination is enabled, read synth_city_get_backlog_coordination. "
            "For current initial implementation, use its private owner_followups challenge with "
            "synth_city_report_owner_followup(action=\"watch\", reason=\"unfinished_authorized_work\"). "
            "This covers an owner that finishes after your last observation.\n"
            "- On an owner settlement notice, read current authority and evidence. Arrange the next "
            "permitted action or report the specific blocker or evidenced completion. Assess the "
            "exact event through synth_city_report_owner_followup. If work remains, register its next "
            "watch after arranging the action. A Mail read is not an event assessment. "
            "A watch grants no approval, retry, lease, merge or milestone authority. Stop on OFF/HOLD."
            "\n\n" + HUMAN_REVIEW_SUMMARY_GUIDANCE
        )

    async def store_assignment(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        *,
        identity: tuple,
        preset_slots: list[AgentTeamSlot],
        owner_slot_id: int,
        brief: str,
        start: CheckedStart | None = None,
    ) -> None:
        """Commit the assignment Mail and the moment the item started together, then wake the owner.

        Raises BriefNotStored when they are not in the database for exactly this start. With ``start`` the same
        transaction decides again, and raises StartRefused when something changed.
        """
        from app.models.schemas import MailMessageCreate
        from app.services.agent_mail_service import agent_mail_service

        sent = False
        try:
            if start is None and await self._assignment_stored(db, item, identity):
                return
            owner_slot = next((slot for slot in preset_slots if slot.id == owner_slot_id), None)
            if owner_slot is None:
                raise BriefNotStored(f"Owner slot {owner_slot_id} is unavailable")
            member_id = (await agent_mail_service.get_or_create_slot_member(db, owner_slot)).id
            if start is not None and not await self._confirm_start(db, item, identity, start):
                await db.commit()
                return
            if start is not None and (host_reason := self._host_wait_reason()) is not None:
                raise StartRefused(host_reason=host_reason)
            # This commits the member row, or keeps the lock of the decision, and then takes the item's writer lock. It
            # must come before the Mail: SQLite commits a savepoint that opened its transaction, so the Mail alone
            # would become visible.
            if not await self._update_current_item(
                db, item, identity, locked=start is not None,
                first_brief_at=func.coalesce(GithubWorkItem.first_brief_at, datetime.utcnow()),
                attention_disposition=None,
                brief_delivery_nudge_at=None, brief_delivery_nudge_count=None,
            ):
                raise BriefNotStored("The start was replaced")
            message = await agent_mail_service.send_message(
                db,
                MailMessageCreate(
                    kind="message",
                    recipient_member_id=member_id,
                    subject=f"Autonomous dispatch: issue #{item.issue_number}",
                    body_markdown=brief,
                    payload={
                        "kind": "github_dispatch_assignment",
                        "work_item_id": item.id,
                        "issue_number": item.issue_number,
                        "scope_id": item.scope_id,
                    },
                ),
                delivery_key=self._brief_key(item),
                commit=False,
            )
            item.brief_message_id = message.id
            # The Mail and first-start marker are still uncommitted. A late hold rolls both back.
            if start is not None and (host_reason := self._host_wait_reason()) is not None:
                raise StartRefused(host_reason=host_reason)
            sent = True
            await db.commit()
        except StartRefused as refusal:
            await recover_session(db, refusal, discard=True)
            raise
        except Exception as error:
            await recover_session(db, error, discard=True)
            await self._require_stored_assignment(db, item, identity, error)
            if not sent and start is not None:
                raise StartRefused from None  # The Mail is older than this start, which nobody has confirmed.
            if not sent:
                return  # An earlier call stored the Mail and woke the owner.
        try:
            await agent_mail_service.auto_nudge_members(
                db,
                {member_id},
                bypass_cooldown=True,
                nudge_prompt=(
                    "Albiex Synth City autonomous dispatch: call "
                    "`synth_city_check_inbox(unread_only=False)` now, find the "
                    f"`Autonomous dispatch: issue #{item.issue_number}` message for "
                    f"work item {item.id}, and execute that assignment now. Follow "
                    "its leader-ack and status-reporting instructions."
                ),
            )
        except Exception as error:
            # The Mail is stored. The reminder for an unread brief wakes the owner again.
            await recover_session(db, error)
            logger.warning("assignment_wake_failed item_id=%s error_type=%s", item.id, type(error).__name__)

    async def _require_stored_assignment(
        self, db: AsyncSession, item: GithubWorkItem, identity: tuple, error: Exception,
    ) -> None:
        """After ``error`` and the rollback, the row decides: both facts are in it, or neither.

        Raises BriefNotStored for a proven absence. An error of this read itself propagates: the outcome is unknown.
        """
        if not await self._assignment_stored(db, item, identity):
            # The type only: a database error quotes the brief, and the brief holds the lease token.
            logger.warning("assignment_not_stored item_id=%s error_type=%s", item.id, type(error).__name__)
            raise BriefNotStored("The assignment Mail was not stored") from None

    @staticmethod
    def _brief_key(item: GithubWorkItem) -> str:
        return f"dispatch-brief:{item.id}:{item.dispatch_nonce}"

    async def _assignment_stored(self, db: AsyncSession, item: GithubWorkItem, identity: tuple) -> bool:
        await db.refresh(item)
        return (
            _item_identity(item) == identity
            and item.first_brief_at is not None
            and item.brief_message_id is not None
            and await db.scalar(select(MailMessage.delivery_key).where(MailMessage.id == item.brief_message_id))
            == self._brief_key(item)
        )

    async def _session_ambiguity_note(
        self, db: AsyncSession, owner_slot_id: int
    ) -> str | None:
        """Return why a slot cannot be safely briefed, if ambiguous."""
        return (await self._session_ambiguity_notes(db, [owner_slot_id]))[owner_slot_id]

    async def _session_ambiguity_notes(
        self, db: AsyncSession, slot_ids: list[int],
    ) -> dict[int, str | None]:
        notes: dict[int, str | None] = dict.fromkeys(slot_ids)
        # Discovery can remove observations for any slot. Capture all
        # candidate counts before refreshing so a lost pane stays visible.
        known_before = {}
        for slot_id in slot_ids:
            if await self._slot_member(db, slot_id) is not None:
                known_before[slot_id] = len(
                    await agent_mail_service.observed_sessions_for_slot(db, slot_id)
                )
        if not known_before:
            return notes
        try:
            await agent_mail_service.sync_observed_sessions(db, strict=True)
        except Exception as caught_error:
            await recover_session(db, caught_error)
            logger.exception(
                "session discovery failed while checking slots %s for ambiguity",
                list(known_before),
            )
            reason = (
                "Session discovery failed, so the owning pane could not be "
                "confirmed. Holding rather than briefing an unknown session."
            )
            notes.update(dict.fromkeys(known_before, reason))
            return notes
        for slot_id, previous_count in known_before.items():
            candidates = await agent_mail_service.observed_sessions_for_slot(db, slot_id)
            if len(candidates) > 1:
                targets = ", ".join(sorted(str(session.tmux_target) for session in candidates))
                notes[slot_id] = (
                    f"{len(candidates)} observed sessions on this slot ({targets}). "
                    "Dispatch cannot safely choose an owner pane. Converge the "
                    "slot to a single session, then this item dispatches itself."
                )
            elif not candidates and previous_count:
                notes[slot_id] = (
                    f"Discovery found no sessions for this slot, but {previous_count} "
                    "was expected. Treating zero as unverified rather than empty."
                )
        return notes

    async def apply_approval_decision(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        scope: TeamGithubScope,
        *,
        decision: str,
        approval_round: int,
        dispatch_nonce: str,
        owner_member_id: int,
    ) -> bool:
        current_owner_exists = exists(
            select(MailTeamMember.id).where(
                MailTeamMember.id == owner_member_id,
                MailTeamMember.team_slot_id == GithubWorkItem.owner_slot_id,
            )
        )
        if decision == "approved":
            result = await db.execute(
                update(GithubWorkItem)
                .where(
                    GithubWorkItem.id == item.id,
                    GithubWorkItem.dispatch_status != "escalated",
                    GithubWorkItem.dispatch_nonce == dispatch_nonce,
                    GithubWorkItem.approval_round_count == approval_round,
                    current_owner_exists,
                )
                .values(updated_at=datetime.utcnow())
                .execution_options(synchronize_session=False)
            )
            await db.commit()
            await db.refresh(item)
            if result.rowcount == 1:
                return True
            if item.dispatch_status == "escalated":
                return False
            if item.dispatch_nonce != dispatch_nonce:
                raise ValueError("stale_nonce")
            owner = await db.get(MailTeamMember, owner_member_id)
            if owner is None or owner.team_slot_id != item.owner_slot_id:
                raise ValueError("stale_approval_owner")
            raise ValueError("approval_round_mismatch")

        now = datetime.utcnow()
        exhausted = approval_round >= scope.max_approval_rounds
        statement = update(GithubWorkItem).where(
            GithubWorkItem.id == item.id,
            GithubWorkItem.dispatch_status != "escalated",
            GithubWorkItem.dispatch_nonce == dispatch_nonce,
            GithubWorkItem.approval_round_count == approval_round,
            current_owner_exists,
        )
        if exhausted:
            statement = statement.values(
                ack_received_at=None,
                ack_approver_member_id=None,
                ack_evidence_message_id=None,
                ack_enforcement_epoch=None,
                ack_approval_round=None,
                last_nudge_at=None,
                dispatch_status="escalated",
                escalation_reason="approval_rounds_exhausted",
                pending_reason=None,
                updated_at=now,
            )
        else:
            statement = statement.values(
                ack_received_at=None,
                ack_approver_member_id=None,
                ack_evidence_message_id=None,
                ack_enforcement_epoch=None,
                ack_approval_round=None,
                last_nudge_at=None,
                approval_round_count=approval_round + 1,
                updated_at=now,
            )
        result = await db.execute(
            statement.execution_options(synchronize_session=False)
        )
        await db.commit()
        await db.refresh(item)
        if result.rowcount != 1:
            if (
                item.approval_round_count == approval_round + 1
                or item.dispatch_status == "escalated"
                and item.escalation_reason == "approval_rounds_exhausted"
            ):
                return False
            if item.dispatch_status == "escalated":
                return False
            if item.dispatch_nonce != dispatch_nonce:
                raise ValueError("stale_nonce")
            owner = await db.get(MailTeamMember, owner_member_id)
            if owner is None or owner.team_slot_id != item.owner_slot_id:
                raise ValueError("stale_approval_owner")
            raise ValueError("approval_round_mismatch")
        if not exhausted:
            return True
        try:
            await self._send_escalation_broadcast(
                db,
                item,
                "approval_rounds_exhausted",
                None,
                owner_may_be_active=True,
            )
        except Exception as caught_error:
            await recover_session(db, caught_error)
            logger.exception(
                "Failed to notify after approval rounds exhausted for item %s",
                item.id,
            )
        return True

    async def _ack_evidence(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        preset_slots: list[AgentTeamSlot],
    ) -> AckEvidence:
        scope = await db.get(TeamGithubScope, item.scope_id)
        preset = await db.get(AgentTeamPreset, scope.preset_id) if scope is not None else None
        leader = self._leader_slot(preset_slots, preset.leader_slot_id if preset else None)
        leader_member = (
            await self._slot_member(db, leader.id) if leader is not None else None
        )
        if leader_member is None:
            return AckEvidence(False, "no_leader")
        owner_member = await self._owner_member(db, item)
        if owner_member is None:
            return AckEvidence(False, "no_owner")
        if owner_member.id == leader_member.id:
            return AckEvidence(False, "self_ack")
        request = (
            await db.execute(
                select(GithubApprovalRequest)
                .where(
                    GithubApprovalRequest.work_item_id == item.id,
                    GithubApprovalRequest.request_kind == "initial_plan",
                )
                .order_by(GithubApprovalRequest.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if request is None or request.request_message_id is None:
            return AckEvidence(False, "no_linkage")
        if item.dispatch_nonce is None:
            return AckEvidence(False, "stale_nonce")
        if request.dispatch_nonce != item.dispatch_nonce:
            return AckEvidence(False, "stale_nonce")
        if item.approval_round_count < 1:
            return AckEvidence(False, "stale_round")
        if request.approval_round != item.approval_round_count:
            return AckEvidence(False, "stale_round")
        if request.owner_member_id != owner_member.id:
            return AckEvidence(False, "stale_approval_owner")
        if request.leader_member_id != leader_member.id:
            return AckEvidence(False, "not_designated_approver")
        if request.status == "rejected":
            return AckEvidence(False, "rejected")
        if request.status != "approved" or request.decision_message_id is None:
            return AckEvidence(False, "no_decision")
        answer = await db.get(MailMessage, request.decision_message_id)
        if answer is None:
            return AckEvidence(False, "no_decision")
        if answer.sender_member_id != leader_member.id:
            return AckEvidence(False, "not_designated_approver")
        if (
            answer.kind != "answer"
            or answer.thread_root_id != request.request_message_id
            or answer.decision != "approved"
            or answer.approval_round != item.approval_round_count
            or answer.delivery_key != f"github-approval:{request.id}:decision"
            or not isinstance(answer.payload, dict)
            or answer.payload.get("approval_request_id") != request.id
        ):
            return AckEvidence(False, "no_decision")
        return AckEvidence(
            True,
            "ok",
            approver_member_id=leader_member.id,
            evidence_message_id=answer.id,
            approval_round=item.approval_round_count,
        )

    async def record_ack_received(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        scope: TeamGithubScope,
    ) -> AckEvidence:
        preset_slots = (
            await db.execute(
                select(AgentTeamSlot)
                .where(AgentTeamSlot.preset_id == scope.preset_id)
                .order_by(AgentTeamSlot.position, AgentTeamSlot.id)
            )
        ).scalars().all()
        evidence = await self._ack_evidence(db, item, list(preset_slots))
        if not evidence.ok:
            return evidence
        item.ack_received_at = datetime.utcnow()
        item.ack_approver_member_id = evidence.approver_member_id
        item.ack_evidence_message_id = evidence.evidence_message_id
        item.ack_enforcement_epoch = 1
        item.ack_approval_round = evidence.approval_round
        item.last_nudge_at = None
        item.updated_at = datetime.utcnow()
        await db.commit()
        return evidence

    async def _advance_queued_handoffs(
        self, db: AsyncSession, scope: TeamGithubScope, *, require_autonomy: bool,
    ) -> None:
        if self._host_wait_reason() or not await end_times.all_stored(host_credit=True):
            return
        item_ids = (await db.scalars(
            select(GithubWorkItem.id)
            .where(GithubWorkItem.scope_id == scope.id, GithubWorkItem.handoff_state == "queued")
            .order_by(GithubWorkItem.handoff_expires_at, GithubWorkItem.id)
        )).all()
        preset_id = scope.preset_id
        for item_id in item_ids:
            await _lock_dispatch_team(db, preset_id)
            if (not await self._dispatch_authorized(db, scope, require_autonomy=require_autonomy)
                    or scope.preset_id != preset_id):
                await db.commit()
                return
            item = await db.get(GithubWorkItem, item_id, populate_existing=True, with_for_update=True)
            if item is None or item.scope_id != scope.id or item.handoff_state != "queued":
                await db.commit()
                continue
            if item.escalation_reason == "review_rounds_exhausted":
                await db.commit()
                continue
            now = datetime.utcnow()
            if self._host_wait_reason() or end_times.open_after(now) < now:  # a wait began after the check above
                await db.commit()
                return
            target_id = item.handoff_target_slot_id
            if item.handoff_expires_at is None or item.handoff_expires_at <= now or target_id is None:
                item.handoff_state = None
                item.handoff_target_slot_id = None
                item.handoff_expires_at = None
                item.updated_at = now
                await db.commit()
                continue
            target = await db.get(AgentTeamSlot, target_id, populate_existing=True)
            oldest = await db.scalar(
                _live_queued_handoffs(now)
                .where(TeamGithubScope.preset_id == preset_id, GithubWorkItem.handoff_target_slot_id == target_id)
                .order_by(GithubWorkItem.handoff_expires_at, GithubWorkItem.id)
                .limit(1)
            )
            if (oldest != item.id or target is None or not target.enabled or target.preset_id != preset_id
                    or await self.slot_is_busy(db, target_id, exclude_item_id=item.id,
                                               include_queued_handoffs=False)):
                await db.commit()
                continue
            if self._host_wait_reason():
                await db.commit()
                return
            promoted = await db.execute(
                update(GithubWorkItem)
                .where(
                    GithubWorkItem.id == item_id,
                    GithubWorkItem.scope_id == scope.id,
                    GithubWorkItem.handoff_state == "queued",
                    GithubWorkItem.handoff_target_slot_id == target_id,
                    GithubWorkItem.handoff_expires_at > now,
                    GithubWorkItem.escalation_reason.is_distinct_from("review_rounds_exhausted"),
                    _eligible_handoff_target(target_id, preset_id),
                )
                .values(handoff_state="pending", handoff_expires_at=None, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if promoted.rowcount != 1:
                await db.commit()
                continue
            await db.refresh(item)
            from app.services import factory_audit_service as audit

            notice_fields = await self._record_handoff_reassignment(
                db, item, actor=audit.derive_actor(actor_kind="scheduler", scheduler="github_dispatch_scheduler"),
                source="github_dispatch_service._advance_queued_handoffs",
            )
            if self._host_wait_reason():
                await recover_session(db, StartRefused(), discard=True)
                return
            await db.commit()
            await self._notify_handoff(db, item_id, target, notice_fields)

    async def withdraw_queued_handoff(
        self, db: AsyncSession, item: GithubWorkItem, scope: TeamGithubScope, *,
        leader_session: MailAgentSession, dispatch_nonce: str | None = None,
    ) -> None:
        from app.services import factory_audit_service as audit
        from app.services.github_coordination_service import CoordinationError, github_coordination_service, hold_code

        # Share the writer with dispatch and promotion. A queue observed before it
        # moved to another attempt, target, or state has no withdrawal authority.
        identity = ("scope_id", "owner_slot_id", "dispatch_nonce", "handoff_state",
                    "handoff_target_slot_id", "handoff_expires_at")
        observed = tuple(getattr(item, field) for field in identity)
        preset_id = scope.preset_id
        await _lock_dispatch_team(db, preset_id)
        await db.refresh(scope)
        await db.refresh(item, with_for_update=True)
        if scope.preset_id != preset_id or tuple(getattr(item, field) for field in identity) != observed:
            raise CoordinationError("handoff_context_changed")
        await db.get(AgentTeamPreset, preset_id, populate_existing=True)
        leader = await github_coordination_service.require_leader(db, scope.id, leader_session)
        if dispatch_nonce is not None and dispatch_nonce != item.dispatch_nonce:
            raise CoordinationError("handoff_context_changed")
        if code := hold_code():
            raise CoordinationError(code)

        now = datetime.utcnow()
        expires_at, target_id = item.handoff_expires_at, item.handoff_target_slot_id
        if (expires_at is None or target_id is None
                or await db.scalar(_live_queued_handoffs(now).where(GithubWorkItem.id == item.id)) is None):
            raise CoordinationError("handoff_not_queued")
        operation_id = f"handoff:item:{item.id}:to:{target_id}:expires:{expires_at.isoformat()}:withdrawn"
        item.handoff_state = item.handoff_target_slot_id = item.handoff_expires_at = None
        item.updated_at = now
        await audit.record_event(
            db, event_kind="handoff_reassignment", source="github_dispatch_service.withdraw_queued_handoff",
            occurred_at=now, actor=audit.derive_actor(actor_kind="member", member_id=leader.member_id,
                                                      session_id=leader.id),
            scope_id=scope.id, item_id=item.id,
            before_values={"status": "queued"}, after_values={"status": "withdrawn"},
            action_outcome="applied", sanitized_reason="queued handoff withdrawn",
            operation_id=operation_id, correlation_id=operation_id,
        )
        if code := hold_code():
            raise CoordinationError(code)
        await db.commit()

    async def initiate_handoff(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        scope: TeamGithubScope,
        *,
        initiating_slot_id: int,
        target_slot_id: int,
        actor: dict | None = None,
    ) -> None:
        """Record a handoff, notifying the target once it is pending.

        A caller that supplies its trusted ``actor`` gets one applied action
        fact in the handoff commit and a separate notice fact: applied, or
        uncertain when the send fails after the commit.
        """
        expected_nonce = item.dispatch_nonce
        await _lock_dispatch_team(db, scope.preset_id)
        await db.refresh(item, with_for_update=True)
        if item.dispatch_nonce != expected_nonce or item.scope_id != scope.id:
            raise ResumeAttemptError("attempt_changed", "The handoff attempt changed")
        if item.owner_slot_id != initiating_slot_id:
            raise ResumeAttemptError("not_item_owner", "Only the current owner may initiate a handoff")
        if item.escalation_reason == "review_rounds_exhausted":
            raise ResumeAttemptError("review_rounds_exhausted", "The review stop requires a decision before handoff")
        target = await db.get(AgentTeamSlot, target_slot_id, populate_existing=True)
        leader_slot_id = await db.scalar(select(AgentTeamPreset.leader_slot_id).where(
            AgentTeamPreset.id == scope.preset_id))
        if (
            target is None
            or target.preset_id != scope.preset_id
            or not target.enabled
            or _ineligible_owner(target, leader_slot_id)
        ):
            raise ResumeAttemptError(
                "invalid_handoff_target",
                "Handoff target must be an eligible build slot in the same team",
            )
        _require_handoff_tier(target.capability_tier, item.issue_difficulty)
        busy = await self.slot_is_busy(db, target_slot_id, exclude_item_id=item.id) or bool(self._host_wait_reason())
        now = datetime.utcnow()
        if (busy and item.handoff_state == "queued" and item.handoff_target_slot_id == target_slot_id
                and item.handoff_expires_at is not None and not end_times.ended(item.handoff_expires_at, now)):
            await db.commit()
            return
        item_id = item.id
        notice_fields = await self._stage_handoff(
            db, item, target_slot_id, busy, now, actor=actor, source="github_dispatch_service.initiate_handoff",
        )
        pending = item.handoff_state == "pending"
        await db.commit()
        if pending:
            await self._notify_handoff(db, item_id, target, notice_fields)

    async def stage_plan_reroute(self, db, item, scope, target_slot_id, *, actor, request_id):
        """Stage a Leader's handoff in the locked initial-decision transaction."""
        preset = await db.get(AgentTeamPreset, scope.preset_id, populate_existing=True)
        if preset is None or not scope.enabled or preset.dispatch_paused:
            raise GithubApprovalError("dispatch_paused")
        if item.approval_round_count >= scope.max_approval_rounds:
            raise GithubApprovalError("approval_rounds_exhausted")
        target = await db.get(AgentTeamSlot, target_slot_id, populate_existing=True, with_for_update=True)
        if (target is None or target.id == item.owner_slot_id or target.preset_id != preset.id
                or not target.enabled or _ineligible_owner(target, preset.leader_slot_id)):
            raise GithubApprovalError("invalid_handoff_target")
        if not tier_allows_difficulty(target.capability_tier, item.issue_difficulty):
            raise GithubApprovalError("handoff_target_below_difficulty")
        workspace = await github_workspace_service.get_leased_workspace(db, item.id)
        if workspace is None or workspace.scope_id != scope.id or workspace.lease_token is None:
            raise GithubApprovalError("lease_not_current")
        busy = await self.slot_is_busy(db, target_slot_id, exclude_item_id=item.id) or bool(self._host_wait_reason())
        item.approval_round_count += 1
        item.last_nudge_at = None
        notice = await self._stage_handoff(
            db, item, target_slot_id, busy, datetime.utcnow(), actor=actor,
            source="github_dispatch_service.stage_plan_reroute", request_id=request_id,
        )
        return (target, notice) if item.handoff_state == "pending" else None

    async def _stage_handoff(self, db, item, target_slot_id, busy, now, *, actor, source, request_id=None):
        if item.escalation_reason == "review_rounds_exhausted":
            raise GithubApprovalError("review_rounds_exhausted")
        async def stage(queued):
            item.handoff_state = "queued" if queued else "pending"
            item.handoff_target_slot_id = target_slot_id
            item.handoff_expires_at = now + HANDOFF_QUEUE_TTL if queued else None
            item.updated_at = now
            if actor is not None:
                return await self._record_handoff_reassignment(db, item, actor=actor, source=source, request_id=request_id)

        busy = busy or bool(self._host_wait_reason())
        if busy or actor is None:
            return await stage(busy)
        # The audit awaits. If a hold arrives there, discard the uncommitted invitation and stage the queue instead.
        async with db.begin_nested() as trial:
            notice = await stage(False)
            if not self._host_wait_reason():
                return notice
            await trial.rollback()
        await db.refresh(item)
        return await stage(True)

    @staticmethod
    async def _record_handoff_reassignment(
        db: AsyncSession, item: GithubWorkItem, *, actor: dict, source: str, request_id: int | None = None,
    ) -> dict:
        from app.services import factory_audit_service as audit

        handoff = (
            f"handoff:item:{item.id}:launch:{item.launch_id}:from:{item.owner_slot_id}:"
            f"to:{item.handoff_target_slot_id}:at:{item.updated_at.isoformat()}:{item.handoff_state}"
        )
        await audit.record_event(
            db,
            event_kind="handoff_reassignment",
            source=source,
            occurred_at=item.updated_at,
            actor=actor,
            scope_id=item.scope_id,
            item_id=item.id,
            request_id=request_id,
            before_values={"owner_slot_id": item.owner_slot_id},
            after_values={"owner_slot_id": item.owner_slot_id},
            action_outcome="applied",
            sanitized_reason=f"handoff {item.handoff_state} to slot {item.handoff_target_slot_id}",
            operation_id=handoff,
            correlation_id=handoff,
        )
        return {
            "event_kind": "handoff_notification",
            "source": source,
            "actor": actor,
            "scope_id": item.scope_id,
            "item_id": item.id,
            "correlation_id": f"{handoff}:notice",
        }

    @staticmethod
    async def _notify_handoff(db: AsyncSession, item_id: int, target: AgentTeamSlot, notice_fields: dict | None) -> None:
        from app.services import factory_audit_service as _audit

        try:
            target_member = await agent_mail_service.get_or_create_slot_member(db, target)
            await agent_mail_service.send_direct_message(
                db,
                recipient_member_id=target_member.id,
                subject=f"GitHub dispatch handoff: work item {item_id}",
                body_markdown=(
                    f"Work item {item_id} is being handed to your slot. Do not work in "
                    "the workspace yet. First call "
                    f"`synth_city_report_dispatch_status(work_item_id={item_id}, "
                    "status=\"handoff_accepted\")` and wait for a 200 response. Then "
                    "call `synth_city_get_work_item_context` to receive the preserved branch "
                    "and lease capability."
                ),
                payload={
                    "kind": "github_dispatch_handoff",
                    "work_item_id": item_id,
                    "target_slot_id": target.id,
                },
                bypass_nudge_cooldown=True,
            )
        except Exception:
            if notice_fields is not None:
                # The committed handoff stands; its notice is unsettled.
                await _audit.record_observation(
                    db,
                    occurred_at=datetime.utcnow(),
                    action_outcome="uncertain",
                    sanitized_reason="handoff notice unsettled after commit",
                    operation_id=f"{notice_fields['correlation_id']}:uncertain",
                    **notice_fields,
                )
            raise
        if notice_fields is not None:
            try:
                await _audit.record_event(
                    db,
                    occurred_at=datetime.utcnow(),
                    action_outcome="applied",
                    sanitized_reason="handoff notice sent",
                    operation_id=f"{notice_fields['correlation_id']}:applied",
                    **notice_fields,
                )
                await db.commit()
            except Exception as caught_error:
                # The notice is already sent; a missing observation never
                # replays it.
                await recover_session(db, caught_error, discard=True)

    async def accept_handoff(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        accepting_slot_id: int,
        *,
        accepting_pane_pid: int,
        accepting_pane_proc_start: str,
        actor: dict | None = None,
    ) -> None:
        if item.handoff_target_slot_id != accepting_slot_id:
            raise ValueError(
                f"slot {accepting_slot_id} cannot accept a handoff targeted at "
                f"{item.handoff_target_slot_id}"
            )
        if item.handoff_state != "pending":
            raise ValueError("handoff state changed before acceptance")
        workspace = await github_workspace_service.get_leased_workspace(db, item.id)
        target = await db.get(AgentTeamSlot, accepting_slot_id)
        if workspace is None or target is None:
            raise ValueError("handoff workspace or target slot is unavailable")
        item_id = item.id
        expected_old_owner_slot_id = item.owner_slot_id
        workspace_id = workspace.id
        await db.commit()
        async with github_workspace_service.config_lock(workspace.id):
            workspace = (
                await db.execute(
                    select(GithubWorkspace)
                    .where(GithubWorkspace.id == workspace_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            item = (
                await db.execute(
                    select(GithubWorkItem)
                    .where(GithubWorkItem.id == item_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if workspace is None or item is None:
                raise ValueError("handoff workspace or work item is unavailable")
            if item.handoff_state != "pending" or item.handoff_target_slot_id != accepting_slot_id:
                raise ValueError("handoff state changed before acceptance")
            if item.escalation_reason == "review_rounds_exhausted":
                raise ResumeAttemptError("review_rounds_exhausted", "The review stop requires a decision before handoff")
            scope = (
                await db.execute(
                    select(TeamGithubScope)
                    .where(TeamGithubScope.id == item.scope_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if scope is None:
                raise ValueError("handoff scope is unavailable")
            target = await db.get(AgentTeamSlot, accepting_slot_id, populate_existing=True)
            if target is None or not target.enabled or target.preset_id != scope.preset_id:
                raise ValueError("handoff target is unavailable")
            _require_handoff_tier(target.capability_tier, item.issue_difficulty)
            if await self.slot_is_busy(db, accepting_slot_id, exclude_item_id=item.id, include_queued_handoffs=False):
                raise ResumeAttemptError("handoff_target_busy", "The handoff target has other work")
            offer = dict(dispatch_nonce=item.dispatch_nonce, owner_slot_id=expected_old_owner_slot_id,
                         handoff_target_slot_id=accepting_slot_id)
            if reason := self._host_wait_reason():
                raise ResumeAttemptError(reason, await self._requeue_held_handoff(db, item_id, offer, actor))
            active_revision = None
            if item.active_scope_revision > 0:
                active_revision = (
                    await db.execute(
                        select(GithubAttemptScopeRevision)
                        .where(
                            GithubAttemptScopeRevision.work_item_id == item.id,
                            GithubAttemptScopeRevision.dispatch_nonce
                            == item.dispatch_nonce,
                            GithubAttemptScopeRevision.revision
                            == item.active_scope_revision,
                            GithubAttemptScopeRevision.status.in_(
                                ("active", "submitted")
                            ),
                        )
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one_or_none()
            old_owner_slot_id = expected_old_owner_slot_id
            expected_leased_at = workspace.leased_at
            lease_token = workspace.lease_token
            push_token_expires_at = workspace.push_token_expires_at
            config_workspace = GithubWorkspace(
                id=workspace.id,
                path=workspace.path,
                kind=workspace.kind,
            )
            snapshot = (
                None
                if workspace.kind == "primary"
                else await github_workspace_service.snapshot_worktree_config(
                    config_workspace
                )
            )
            now = datetime.utcnow()
            pending_handoff = (
                GithubWorkItem.id == item.id,
                GithubWorkItem.scope_id == scope.id,
                GithubWorkItem.owner_slot_id == old_owner_slot_id,
                GithubWorkItem.handoff_state == "pending",
                GithubWorkItem.handoff_target_slot_id == accepting_slot_id,
                GithubWorkItem.escalation_reason.is_distinct_from("review_rounds_exhausted"),
            )
            item_update = (
                update(GithubWorkItem)
                .where(
                    *pending_handoff,
                    _eligible_handoff_target(accepting_slot_id, scope.preset_id),
                )
                .values(
                    owner_slot_id=accepting_slot_id,
                    handoff_state="accepted",
                    handoff_target_slot_id=None,
                    routing_method="reassigned",
                    ack_received_at=None,
                    ack_approver_member_id=None,
                    ack_evidence_message_id=None,
                    ack_enforcement_epoch=None,
                    ack_approval_round=None,
                    last_nudge_at=None,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            if active_revision is not None:
                item_update = item_update.values(
                    dispatch_status="escalated",
                    escalation_reason=restored_escalation_reason(active_revision),
                    recovery_escalated_at=now,
                    pending_reason=None,
                    continuation_nudged_at=None,
                    status_note=(
                        "The active continuation was superseded by handoff. The new "
                        "owner must propose and receive approval for a fresh revision."
                    ),
                )
                if (active_revision.status == "submitted" and active_revision.phase == "implementation"
                        and active_revision.owner_slot_id == old_owner_slot_id and active_revision.submitted_head_sha
                        and item.pr_number is not None and lease_token is not None
                        and github_approval_service.lease_token_matches(
                            lease_token, active_revision.expected_lease_token_hash)):
                    negative_review = exists(select(GithubRevisionReview.id).join(
                        GithubRequiredCheckWatch, GithubRequiredCheckWatch.id == GithubRevisionReview.watch_id,
                    ).where(
                        GithubRevisionReview.work_item_id == item.id,
                        GithubRevisionReview.revision_id == active_revision.id,
                        GithubRevisionReview.dispatch_nonce == item.dispatch_nonce,
                        GithubRevisionReview.head_sha == active_revision.submitted_head_sha,
                        GithubRevisionReview.status == "active",
                        GithubRevisionReview.verdict == "changes_required",
                        GithubRevisionReview.expected_lease_token_hash == active_revision.expected_lease_token_hash,
                        GithubRequiredCheckWatch.dispatch_nonce == item.dispatch_nonce,
                        GithubRequiredCheckWatch.scope_revision == active_revision.revision,
                        GithubRequiredCheckWatch.pr_number == item.pr_number,
                        GithubRequiredCheckWatch.owner_slot_id == old_owner_slot_id,
                        GithubRequiredCheckWatch.head_sha == active_revision.submitted_head_sha,
                        GithubRequiredCheckWatch.reviewer_member_id == GithubRevisionReview.reviewer_member_id,
                    ))
                    if (await db.scalar(select(negative_review))
                            and not await github_approval_service.amendment_count_limits_reached(db, item, scope)):
                        item_update = item_update.where(
                            GithubWorkItem.dispatch_status == item.dispatch_status,
                            GithubWorkItem.dispatch_nonce == item.dispatch_nonce,
                            GithubWorkItem.active_scope_revision == active_revision.revision,
                            GithubWorkItem.pr_number == item.pr_number,
                            negative_review,
                            exists(select(GithubAttemptScopeRevision.id).where(
                                GithubAttemptScopeRevision.id == active_revision.id,
                                GithubAttemptScopeRevision.status == "submitted",
                                GithubAttemptScopeRevision.submitted_head_sha == active_revision.submitted_head_sha,
                            )),
                        ).values(dispatch_status="dispatched", escalation_reason=None,
                            status_note="Handoff accepted after changes required. The new owner needs a fresh "
                                        "approved amendment before editing.")
            item_result = await db.execute(item_update)
            if item_result.rowcount != 1:
                current_tier = (await db.execute(
                    select(AgentTeamSlot.capability_tier, GithubWorkItem.issue_difficulty)
                    .select_from(GithubWorkItem)
                    .join(AgentTeamSlot, AgentTeamSlot.id == accepting_slot_id)
                    .where(
                        *pending_handoff,
                        AgentTeamSlot.preset_id == scope.preset_id,
                        AgentTeamSlot.enabled.is_(True),
                    )
                )).one_or_none()
                await db.rollback()
                if current_tier is not None:
                    _require_handoff_tier(*current_tier)
                raise ValueError("handoff state changed before acceptance")
            workspace_result = await db.execute(
                update(GithubWorkspace)
                .where(
                    GithubWorkspace.id == workspace.id,
                    GithubWorkspace.scope_id == item.scope_id,
                    GithubWorkspace.leased_item_id == item.id,
                    GithubWorkspace.lease_token == lease_token,
                    GithubWorkspace.leased_at == expected_leased_at,
                )
                .values(
                    leased_owner_pid=accepting_pane_pid,
                    leased_owner_proc_start=accepting_pane_proc_start,
                    lease_last_owner_contact_at=now,
                    push_token_expires_at=None,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            owner_bound_revisions = (
                await db.execute(
                    select(GithubAttemptScopeRevision).where(
                        GithubAttemptScopeRevision.work_item_id == item.id,
                        GithubAttemptScopeRevision.dispatch_nonce
                        == item.dispatch_nonce,
                        GithubAttemptScopeRevision.owner_slot_id
                        == old_owner_slot_id,
                        GithubAttemptScopeRevision.status.in_(
                            ("proposed", "approved", "active", "submitted")
                        ),
                    )
                )
            ).scalars().all()
            revision_ids = [revision.id for revision in owner_bound_revisions]
            if revision_ids:
                await db.execute(
                    update(GithubAttemptScopeRevision)
                    .where(
                        GithubAttemptScopeRevision.id.in_(revision_ids),
                        GithubAttemptScopeRevision.status.in_(
                            ("proposed", "approved", "active", "submitted")
                        ),
                    )
                    .values(status="superseded")
                    .execution_options(synchronize_session=False)
                )
                pending_requests = (
                    await db.execute(
                        select(GithubApprovalRequest).where(
                            GithubApprovalRequest.scope_revision_id.in_(revision_ids),
                            GithubApprovalRequest.request_kind == "continuation",
                            GithubApprovalRequest.status == "pending",
                        )
                    )
                ).scalars().all()
                if pending_requests:
                    request_ids = [request.id for request in pending_requests]
                    request_message_ids = [
                        request.request_message_id
                        for request in pending_requests
                        if request.request_message_id is not None
                    ]
                    await db.execute(
                        update(GithubApprovalRequest)
                        .where(
                            GithubApprovalRequest.id.in_(request_ids),
                            GithubApprovalRequest.status == "pending",
                        )
                        .values(status="superseded", superseded_at=now)
                        .execution_options(synchronize_session=False)
                    )
                    # #1239: their decision waits end with them, unattributed.
                    await decision_waits.record_wait_ended(
                        db, request_ids, outcome="superseded", ended_at=now,
                        source="github_dispatch_service.accept_handoff")
                    if request_message_ids:
                        await db.execute(
                            update(MailMessage)
                            .where(
                                MailMessage.id.in_(request_message_ids),
                                MailMessage.request_status == "pending",
                            )
                            .values(request_status="superseded")
                            .execution_options(synchronize_session=False)
                        )
                remaining_authority = (
                    await db.execute(
                        select(func.count(GithubAttemptScopeRevision.id)).where(
                            GithubAttemptScopeRevision.id.in_(revision_ids),
                            GithubAttemptScopeRevision.status.in_(
                                ("proposed", "approved", "active", "submitted")
                            ),
                        )
                    )
                ).scalar_one()
                if remaining_authority:
                    await db.rollback()
                    raise ValueError("handoff continuation authority changed")
            if workspace_result.rowcount != 1:
                await db.rollback()
                raise ValueError("handoff state changed before acceptance")
            if actor is not None:
                # C09/A12: the acceptance fact is written before the external
                # effects in the acceptance transaction. An audit failure
                # therefore causes no revocation or identity write, and a
                # later external failure rolls this fact back with the rest.
                from app.services import factory_audit_service as _audit
                acceptance = (
                    f"handoff_acceptance:item:{item_id}:from:{old_owner_slot_id}:"
                    f"to:{accepting_slot_id}:at:{now.isoformat()}"
                )
                await _audit.record_event(
                    db,
                    event_kind="handoff_acceptance",
                    source="github_dispatch_service.accept_handoff",
                    occurred_at=now,
                    actor=actor,
                    scope_id=scope.id,
                    item_id=item_id,
                    revision_id=active_revision.id if active_revision is not None else None,
                    before_values={"owner_slot_id": old_owner_slot_id},
                    after_values={"owner_slot_id": accepting_slot_id},
                    action_outcome="applied",
                    sanitized_reason="handoff accepted",
                    operation_id=acceptance,
                    correlation_id=acceptance,
                )
            # R07: each external stage is tracked so a failure after it keeps
            # the known effect and its uncertainty.
            effects = {"push_access": "not_attempted",
                       "worktree_identity": "not_attempted",
                       "restoration": "not_needed"}
            if reason := self._host_wait_reason():
                raise ResumeAttemptError(reason, await self._requeue_held_handoff(db, item_id, offer, actor))
            revoked, detail = False, None

            async def settle_refusal(exc: BaseException) -> None:
                nonlocal detail
                if revoked and push_token_expires_at is not None:
                    await self._keep_push_revocation(db, workspace_id, lease_token, push_token_expires_at)
                if isinstance(exc, ResumeAttemptError):
                    detail = await self._requeue_held_handoff(db, item_id, offer, actor)

            try:
                revoked = await github_workspace_service.revoke_push_token(
                    scope,
                    workspace,
                    owner_slot_id=old_owner_slot_id,
                )
                # R07: the push-access revocation is an external effect that
                # the SQL rollback below cannot undo.
                effects["push_access"] = "revoked_or_not_held"
                if workspace.kind != "primary":
                    effects["worktree_identity"] = "unknown"
                    await github_workspace_service.apply_slot_identity(
                        config_workspace,
                        display_name=target.display_name,
                        slot_id=target.id,
                    )
                    effects["worktree_identity"] = "applied"
                if reason := self._host_wait_reason():
                    raise ResumeAttemptError(reason, "The host holds new work")
                await db.commit()
            except BaseException as exc:
                await db.rollback()
                if snapshot is not None:
                    try:
                        await github_workspace_service.restore_worktree_config(
                            config_workspace,
                            snapshot,
                        )
                        effects["restoration"] = "restored"
                    except GithubWorkspaceConfigError as restore_exc:
                        effects["restoration"] = "restore_failed"
                        repair = (
                            "Handoff failed and the prior worktree identity could "
                            f"not be restored: {restore_exc}"
                        )
                        await github_workspace_service._record_config_repair_note(
                            db,
                            workspace_id=workspace_id,
                            item_id=item_id,
                            detail=repair,
                        )
                        await settle_refusal(exc)
                        if not isinstance(exc, Exception):
                            raise exc from restore_exc
                        raise HandoffExternalEffectError(repair, effects) from restore_exc
                await settle_refusal(exc)
                if not isinstance(exc, Exception):
                    raise
                if isinstance(exc, GithubWorkspaceCredentialRevokeError):
                    raise
                raise HandoffExternalEffectError(
                    detail or f"handoff identity update failed: {exc}", effects) from exc
        await db.refresh(item)
        await db.refresh(workspace)

    async def _requeue_held_handoff(self, db: AsyncSession, item_id: int, offer: dict, actor: dict | None) -> str:
        """#3713: roll back an acceptance that a host hold refuses, and let the promotion offer the handoff again.

        Only this offer, and only while the queue can offer it. Otherwise it stays as it is. Returns the answer.
        """
        await db.rollback()
        now, detail = datetime.utcnow(), "The host holds new work"
        try:
            requeued = await db.execute(
                update(GithubWorkItem)
                .where(
                    GithubWorkItem.id == item_id,
                    *(getattr(GithubWorkItem, name) == value for name, value in offer.items()),
                    GithubWorkItem.handoff_state == "pending",
                    GithubWorkItem.retry_requested_at.is_(None),
                    GithubWorkItem.escalation_reason.is_distinct_from("review_rounds_exhausted"),
                    occupied_work_condition(),
                )
                .values(handoff_state="queued", handoff_expires_at=now + HANDOFF_QUEUE_TTL, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if requeued.rowcount == 1:
                if actor is not None:
                    item = await db.get(GithubWorkItem, item_id, populate_existing=True)
                    await self._record_handoff_reassignment(
                        db, item, actor=actor, source="github_dispatch_service.accept_handoff")
                detail += ". The handoff is queued and will be offered again after the hold."
            await db.commit()
        except Exception as error:
            await recover_session(db, error, discard=True)
            logger.warning("Handoff of work item %s: not queued after the hold refused it: %s", item_id, type(error).__name__)
            return "The host holds new work"
        return detail

    @staticmethod
    async def _keep_push_revocation(
        db: AsyncSession, workspace_id: int, lease_token: str, expires_at: datetime,
    ) -> None:
        """#3713: GitHub confirmed the revocation, and the rollback took its record back. The next acceptance needs it.

        The caller holds ``config_lock``. A new lease or a new token keeps its own end time.
        """
        try:
            await db.execute(
                update(GithubWorkspace)
                .where(
                    GithubWorkspace.id == workspace_id,
                    GithubWorkspace.lease_token == lease_token,
                    GithubWorkspace.push_token_expires_at == expires_at,
                )
                .values(push_token_expires_at=None, updated_at=datetime.utcnow())
                .execution_options(synchronize_session=False)
            )
            await db.commit()
        except Exception as error:
            await recover_session(db, error, discard=True)
            logger.warning("Workspace %s: the push revocation could not be kept: %s", workspace_id, type(error).__name__)

    @staticmethod
    async def _items_in_turn(db: AsyncSession, *filters: ColumnElement[bool]) -> AsyncIterator[GithubWorkItem]:
        """The items of one round. Each is read again when its turn comes, and left out when it no longer matches."""
        for item_id in (await db.scalars(select(GithubWorkItem.id).where(*filters))).all():
            item = await db.scalar(select(GithubWorkItem).where(GithubWorkItem.id == item_id, *filters)
                                   .execution_options(populate_existing=True))
            if item is not None:
                yield item

    async def monitor_dispatched(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        preset_slots: list[AgentTeamSlot],
        wake_state_by_slot: dict[int, str] | None = None,
    ) -> None:
        # #938: advance the advisory effort ledger of this scope's limited items; it never ends or expires work.
        from app.services.github_effort_limit_service import effort_limit_service
        from app.services.host_time_away import time_away
        from app.services.owner_observation_pause import expire_waiting_observations

        scope_id, preset_id = scope.id, scope.preset_id
        observed_before = datetime.utcnow()
        await effort_limit_service.tick_scope(db, scope)
        # #1338: close the operator waits (holds, pauses) that ended without a release, for every item of the scope.
        try:
            if await decision_waits.reconcile_operator_waits(db, scope_id=scope.id, now=datetime.now(UTC)):
                await db.commit()
        except Exception as exc:  # noqa: BLE001  (advisory accounting must never break the monitor)
            # Drop the pass's writes and reload what the monitor still holds; a bare rollback would expire them.
            await recover_session(db, exc, discard=True)
            logger.warning("operator_wait_reconcile_failed scope_id=%s error_type=%s", scope.id, type(exc).__name__)
        if time_away.timers_wait(preset_id):
            return
        enabled = sorted(
            [slot for slot in preset_slots if slot.enabled],
            key=lambda slot: slot.position,
        )
        if not enabled:
            await expire_waiting_observations(db, scope_id, GithubWorkItem.active_scope_revision == 0,
                                              now=observed_before)
            return
        preset = await db.get(AgentTeamPreset, scope.preset_id, populate_existing=True)
        leader = next((slot for slot in enabled if preset is not None
                       and slot.id == preset.leader_slot_id), enabled[0])

        if wake_state_by_slot is None:
            from app.services.agent_mail_service import agent_mail_service

            members = await agent_mail_service.list_team(db)
            wake_state_by_slot = {
                member.team_slot_id: member.wake_state
                for member in members
                if member.team_slot_id is not None
            }
        leader_wake = wake_state_by_slot.get(leader.id)

        async for item in self._items_in_turn(
            db,
            GithubWorkItem.scope_id == scope.id,
            GithubWorkItem.dispatch_status == "dispatched",
            # Unbriefed claims belong to the start/release pass, not owner-contact timers.
            GithubWorkItem.first_brief_at.is_not(None),
            GithubWorkItem.pr_number.is_(None),
            GithubWorkItem.active_scope_revision == 0,
            or_(GithubWorkItem.handoff_state.is_(None), GithubWorkItem.handoff_state == "accepted"),
        ):
            if time_away.timers_wait(preset_id):
                return
            if self._within_registration_grace(item):
                continue
            if leader_wake == "offline":
                await self.escalate(db, item, "leader_offline")
                continue
            owner_wake = (
                wake_state_by_slot.get(item.owner_slot_id)
                if item.owner_slot_id is not None
                else None
            )
            if owner_wake == "offline":
                await self.escalate(db, item, "owner_offline")
                continue
            if not await self._brief_delivered(db, item):
                if time_away.timers_wait(preset_id):
                    return
                anchor = item.brief_delivery_nudge_at
                if anchor is None:
                    await self._nudge_owner_for_brief(db, item)
                    continue
                preset = await db.get(AgentTeamPreset, scope.preset_id, populate_existing=True)
                _, brief_grace = owner_contact_windows(preset)
                if datetime.utcnow() - anchor <= timedelta(
                    seconds=brief_grace
                ):
                    continue
                if (
                    item.brief_delivery_nudge_count or 0
                ) < settings.github_brief_delivery_max_nudges:
                    await self._nudge_owner_for_brief(db, item)
                    continue
                if time_away.timers_wait(preset_id):
                    return
                await self.escalate(db, item, "brief_unread")
                continue
            if not self._ack_satisfied(item):
                request = await github_approval_service.pending_initial_for_attempt(db, item)
                if request is not None:
                    await self._monitor_leader_ack(db, scope, item, leader, request)
                    continue
            from app.services.factory_delivery_policy import effective_policy
            from app.services.native_owner_contact import contact_context, refresh_contact_context, renew_native_owner_contact
            workspace = await github_workspace_service.get_leased_workspace(db, item.id)
            expected_contact = contact_context(item, workspace)
            await renew_native_owner_contact(db, scope, item, workspace)
            if not await refresh_contact_context(db, item, workspace, None, expected_contact):
                continue
            preset = await db.get(AgentTeamPreset, scope.preset_id, populate_existing=True)
            idle_seconds, grace_seconds = owner_contact_windows(preset, effective_policy(item, scope))
            idle_anchor = max(value for value in (
                item.updated_at or item.created_at,
                workspace.lease_last_owner_contact_at if workspace is not None else None,
            ) if value is not None)
            idle_overdue = datetime.utcnow() - idle_anchor > timedelta(
                seconds=idle_seconds
            )
            from app.services.owner_observation_pause import initial_recovery_grace
            idle_overdue = idle_overdue or await initial_recovery_grace(db, item, idle_anchor)
            if time_away.timers_wait(preset_id):
                return
            if not idle_overdue:
                continue
            if item.last_nudge_at is None or item.last_nudge_at < idle_anchor:
                await self._nudge_owner_for_progress(db, item)
            elif datetime.utcnow() - item.last_nudge_at > timedelta(
                seconds=grace_seconds
            ):
                from app.services.owner_observation_pause import handle_observation_gap
                if await handle_observation_gap(db, scope, item):
                    continue
                if time_away.timers_wait(preset_id):
                    return
                await self.escalate(db, item, "owner_idle_timeout")
        if time_away.timers_wait(preset_id):
            return
        await expire_waiting_observations(db, scope_id, GithubWorkItem.active_scope_revision == 0,
                                          now=observed_before)
        await db.commit()

    @staticmethod
    def _log_continuation_monitor(
        item: GithubWorkItem,
        *,
        anchor: datetime | None,
        elapsed_seconds: float | None,
        action: str,
        block_code: str | None = None,
    ) -> None:
        logger.debug(
            "github continuation monitor",
            extra={
                "monitor_name": "monitor_continuation",
                "work_item_id": item.id,
                "active_scope_revision": item.active_scope_revision,
                "attempt_phase": item.attempt_phase,
                "dispatch_status": item.dispatch_status,
                "grace_anchor": anchor.isoformat() if anchor is not None else None,
                "elapsed_grace_seconds": elapsed_seconds,
                "monitor_action": action,
                "block_code": block_code,
            },
        )

    @staticmethod
    def _log_recovery_monitor(
        item: GithubWorkItem,
        *,
        revision: GithubAttemptScopeRevision | None,
        anchor: datetime | None,
        now: datetime,
        action: str,
        block_code: str | None = None,
    ) -> None:
        logger.debug(
            "github recovery monitor",
            extra={
                "monitor_name": "monitor_recovery",
                "work_item_id": item.id,
                "active_scope_revision": item.active_scope_revision,
                "attempt_phase": item.attempt_phase,
                "dispatch_status": item.dispatch_status,
                "scope_revision": revision.revision if revision is not None else None,
                "revision_phase": revision.phase if revision is not None else None,
                "revision_status": revision.status if revision is not None else None,
                "grace_anchor": anchor.isoformat() if anchor is not None else None,
                "elapsed_grace_seconds": (
                    max((now - anchor).total_seconds(), 0)
                    if anchor is not None
                    else None
                ),
                "monitor_action": action,
                "block_code": block_code,
            },
        )

    async def monitor_continuation(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        preset_slots: list[AgentTeamSlot],
        recovery_only_attempt: GithubRecoveryOnlyAttempt | None = None,
    ) -> None:
        from app.services.host_time_away import time_away
        from app.services.owner_observation_pause import expire_waiting_observations

        scope_id, preset_id = scope.id, scope.preset_id
        if time_away.timers_wait(preset_id):
            return
        observed_before = datetime.utcnow()
        enabled_slot_ids = {slot.id for slot in preset_slots if slot.enabled}
        item_filters = (
            GithubWorkItem.active_scope_revision > 0,
            *(recovery_only_attempt.item_filters() if recovery_only_attempt else ()),
        )
        async for item in self._items_in_turn(
            db,
            GithubWorkItem.scope_id == scope.id,
            GithubWorkItem.dispatch_status == "dispatched",
            GithubWorkItem.pr_number.is_not(None),
            *item_filters,
        ):
            if time_away.timers_wait(preset_id):
                return
            revision = (
                await db.execute(
                    select(GithubAttemptScopeRevision).where(
                        GithubAttemptScopeRevision.work_item_id == item.id,
                        GithubAttemptScopeRevision.dispatch_nonce
                        == item.dispatch_nonce,
                        GithubAttemptScopeRevision.revision
                        == item.active_scope_revision,
                        GithubAttemptScopeRevision.status == "active",
                    )
                )
            ).scalar_one_or_none()
            if revision is None:
                self._log_continuation_monitor(
                    item,
                    anchor=item.continuation_activated_at,
                    elapsed_seconds=None,
                    action="skip",
                    block_code="active_revision_missing",
                )
                continue
            if item.owner_slot_id not in enabled_slot_ids:
                self._log_continuation_monitor(
                    item,
                    anchor=item.continuation_activated_at,
                    elapsed_seconds=None,
                    action="skip",
                    block_code="owner_slot_unavailable",
                )
                continue
            owner_member = await self._owner_member(db, item)
            if owner_member is None:
                self._log_continuation_monitor(
                    item,
                    anchor=item.continuation_activated_at,
                    elapsed_seconds=None,
                    action="skip",
                    block_code="owner_member_unavailable",
                )
                continue
            workspace = await github_workspace_service.get_leased_workspace(db, item.id)
            from app.services.factory_delivery_policy import effective_policy
            from app.services.native_owner_contact import contact_context, refresh_contact_context, renew_native_owner_contact
            expected_contact = contact_context(item, workspace, revision)
            await renew_native_owner_contact(db, scope, item, workspace, revision)
            if not await refresh_contact_context(db, item, workspace, revision, expected_contact):
                continue
            preset = await db.get(AgentTeamPreset, scope.preset_id, populate_existing=True)
            idle_seconds, grace_seconds = owner_contact_windows(preset, effective_policy(item, scope))
            if time_away.timers_wait(preset_id):
                return
            now = datetime.utcnow()
            anchors = [
                value
                for value in (
                    item.continuation_activated_at,
                    workspace.lease_last_owner_contact_at
                    if workspace is not None
                    else None,
                )
                if value is not None
            ]
            if not anchors:
                self._log_continuation_monitor(
                    item,
                    anchor=None,
                    elapsed_seconds=None,
                    action="skip",
                    block_code="continuation_anchor_missing",
                )
                continue
            anchor = max(anchors)
            elapsed = now - anchor
            if elapsed <= timedelta(seconds=idle_seconds):
                continue
            if (
                item.continuation_nudged_at is None
                or item.continuation_nudged_at < anchor
            ):
                await self.notify_owner(
                    db,
                    item,
                    subject=f"Continuation progress check: issue #{item.issue_number}",
                    body_markdown=(
                        f"Continuation revision {item.active_scope_revision} for issue "
                        f"#{item.issue_number} has not reported recent progress. "
                        "Continue within the approved scope or request new approval; "
                        "do not reset the preserved attempt."
                    ),
                    payload={
                        "kind": "github_dispatch_continuation_idle_nudge",
                        "work_item_id": item.id,
                        "scope_revision": item.active_scope_revision,
                    },
                    delivery_key=(
                        f"github-continuation:{item.id}:"
                        f"{item.active_scope_revision}:idle:{anchor.isoformat()}"
                    ),
                )
                item.continuation_nudged_at = now
                item.updated_at = now
                await db.commit()
                self._log_continuation_monitor(
                    item,
                    anchor=anchor,
                    elapsed_seconds=elapsed.total_seconds(),
                    action="nudge_owner",
                )
                continue
            if now - item.continuation_nudged_at <= timedelta(seconds=grace_seconds):
                continue
            from app.services.owner_observation_pause import handle_observation_gap
            if await handle_observation_gap(db, scope, item):
                continue
            if time_away.timers_wait(preset_id):
                return
            revision.status = "superseded"
            await self.escalate(
                db,
                item,
                "owner_idle_timeout",
                (
                    f"Continuation revision {revision.revision} became idle after "
                    "one progress nudge. The PR, workspace, nonce, and attempt "
                    "history remain preserved."
                ),
            )
            await db.commit()
            self._log_continuation_monitor(
                item,
                anchor=anchor,
                elapsed_seconds=elapsed.total_seconds(),
                action="escalate_idle",
            )
        if not time_away.timers_wait(preset_id):
            await expire_waiting_observations(db, scope_id, *item_filters, now=observed_before)

    async def monitor_recovery(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        preset_slots: list[AgentTeamSlot],
        recovery_only_attempt: GithubRecoveryOnlyAttempt | None = None,
    ) -> None:
        preset = await db.get(AgentTeamPreset, scope.preset_id)
        if (
            preset is None
            or not preset.autonomy_enabled
            or not scope.enabled
            or not scope.continuation_enabled
        ):
            return
        enabled_slot_ids = {slot.id for slot in preset_slots if slot.enabled}
        items = (
            await db.execute(
                select(GithubWorkItem).where(
                    GithubWorkItem.scope_id == scope.id,
                    GithubWorkItem.dispatch_status == "escalated",
                    *(recovery_only_attempt.item_filters() if recovery_only_attempt else ()),
                )
            )
        ).scalars().all()
        now = datetime.utcnow()
        recovery_nudge_cooldown = timedelta(
            seconds=settings.github_recovery_nudge_cooldown_seconds
        )
        leader_nudge_cooldown = timedelta(
            seconds=settings.github_continuation_leader_nudge_cooldown_seconds
        )
        owner_ack_nudge_cooldown = timedelta(
            seconds=settings.github_continuation_owner_ack_nudge_cooldown_seconds
        )

        for item in items:
            await self._reconcile_revision_exhaustion(
                db,
                scope,
                item,
                now=now,
            )
            if item.escalation_reason not in continuation_reasons(scope):
                self._log_recovery_monitor(
                    item,
                    revision=None,
                    anchor=None,
                    now=now,
                    action="skip",
                    block_code="continuation_reason_not_allowed",
                )
                continue
            if (
                item.pr_number is None
                or item.owner_slot_id is None
                or item.owner_slot_id not in enabled_slot_ids
                or not item.dispatch_nonce
            ):
                self._log_recovery_monitor(
                    item,
                    revision=None,
                    anchor=None,
                    now=now,
                    action="skip",
                    block_code="attempt_identity_incomplete",
                )
                continue
            workspace = await github_workspace_service.get_leased_workspace(db, item.id)
            if workspace is None or workspace.lease_token is None:
                self._log_recovery_monitor(
                    item,
                    revision=None,
                    anchor=None,
                    now=now,
                    action="skip",
                    block_code="workspace_lease_required",
                )
                continue
            owner = await self._owner_member(db, item)
            if owner is None or owner.team_slot_id != item.owner_slot_id:
                self._log_recovery_monitor(
                    item,
                    revision=None,
                    anchor=None,
                    now=now,
                    action="skip",
                    block_code="owner_member_unavailable",
                )
                continue
            cancelled_revision = (
                await db.execute(
                    select(GithubAttemptScopeRevision)
                    .where(
                        GithubAttemptScopeRevision.work_item_id == item.id,
                        GithubAttemptScopeRevision.dispatch_nonce
                        == item.dispatch_nonce,
                        GithubAttemptScopeRevision.status == "superseded",
                        GithubAttemptScopeRevision.cancelled_at.is_not(None),
                    )
                    .order_by(
                        GithubAttemptScopeRevision.cancelled_at.desc(),
                        GithubAttemptScopeRevision.id.desc(),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if cancelled_revision is not None:
                cancellation_notice = (
                    await db.execute(
                        select(MailMessage.id).where(
                            MailMessage.delivery_key
                            == github_approval_service.active_cancellation_delivery_key(
                                cancelled_revision
                            )
                        )
                    )
                ).scalar_one_or_none()
                if cancellation_notice is None:
                    try:
                        await github_approval_service.ensure_active_cancellation_notice(
                            db,
                            item,
                            cancelled_revision,
                        )
                    except Exception as caught_error:
                        await recover_session(db, caught_error)
                        logger.exception(
                            "Recovery monitor could not repair active continuation "
                            "cancellation notice for work item %s",
                            item.id,
                        )
                        self._log_recovery_monitor(
                            item,
                            revision=cancelled_revision,
                            anchor=cancelled_revision.cancelled_at,
                            now=now,
                            action="skip",
                            block_code="cancellation_notice_failed",
                        )
                        continue
                    self._log_recovery_monitor(
                        item,
                        revision=cancelled_revision,
                        anchor=cancelled_revision.cancelled_at,
                        now=now,
                        action="repair_cancellation_notice",
                    )
                    continue
            transport = (
                await db.execute(
                    select(GithubApprovalRequest, GithubAttemptScopeRevision)
                    .join(
                        GithubAttemptScopeRevision,
                        GithubAttemptScopeRevision.id
                        == GithubApprovalRequest.scope_revision_id,
                    )
                    .where(
                        GithubApprovalRequest.work_item_id == item.id,
                        GithubApprovalRequest.request_kind == "continuation",
                        or_(
                            (
                                (GithubApprovalRequest.status == "pending")
                                & (GithubAttemptScopeRevision.status == "proposed")
                            ),
                            (
                                (GithubApprovalRequest.status == "approved")
                                & (GithubAttemptScopeRevision.status == "approved")
                            ),
                            (
                                (GithubApprovalRequest.status == "rejected")
                                & GithubApprovalRequest.decision_message_id.is_(None)
                                & (GithubAttemptScopeRevision.status == "rejected")
                            ),
                        ),
                    )
                    .order_by(GithubApprovalRequest.id.desc())
                    .limit(1)
                )
            ).one_or_none()
            if transport is not None:
                request, revision = transport
                try:
                    repair_action = (
                        await github_approval_service.repair_continuation_transport(
                            db,
                            item,
                            request,
                            revision,
                            leader_nudge_cooldown=leader_nudge_cooldown,
                            owner_ack_nudge_cooldown=owner_ack_nudge_cooldown,
                        )
                    )
                except MailDeliveryIntegrityError as error:
                    await recover_session(db, error)
                    logger.warning(
                        "Recovery transport Mail delivery failed for work item %s", item.id,
                    )
                    self._log_recovery_monitor(
                        item,
                        revision=revision,
                        anchor=None,
                        now=now,
                        action="skip",
                        block_code="recovery_transport_delivery_failed",
                    )
                    continue
                except GithubApprovalError as exc:
                    logger.exception(
                        "Recovery monitor could not repair continuation transport "
                        "for work item %s",
                        item.id,
                    )
                    self._log_recovery_monitor(
                        item,
                        revision=revision,
                        anchor=None,
                        now=now,
                        action="skip",
                        block_code=exc.detail,
                    )
                    continue
                self._log_recovery_monitor(
                    item,
                    revision=revision,
                    anchor=(
                        revision.last_ack_nudge_at
                        if request.status == "approved"
                        else revision.last_delivery_attempt_at
                    ),
                    now=now,
                    action=repair_action,
                )
                continue
            revision_count, failed_head_count = (
                await github_approval_service.continuation_budget_usage(
                    db,
                    item.id,
                    item.dispatch_nonce,
                )
            )
            if (
                revision_count >= scope.max_continuation_revisions
                or failed_head_count >= scope.max_continuation_failed_heads
            ):
                note = (
                    "Automatic continuation stopped because the attempt-wide "
                    "revision or failed-head budget was exhausted."
                )
                # The item is already escalated, so a newer decision can differ in the reason only.
                if not await self._claim_as_read(db, item, "escalation_reason"):
                    continue
                self._apply_escalation(
                    item,
                    "continuation_budget_exhausted",
                    note,
                    preserve_existing_reason=False,
                )
                await db.commit()
                try:
                    await self._send_escalation_broadcast(
                        db,
                        item,
                        "continuation_budget_exhausted",
                        note,
                        owner_may_be_active=False,
                    )
                except Exception as caught_error:
                    await recover_session(db, caught_error)
                    logger.exception(
                        "Failed to send continuation budget escalation for item %s",
                        item.id,
                    )
                self._log_recovery_monitor(
                    item,
                    revision=None,
                    anchor=None,
                    now=now,
                    action="escalate_budget",
                    block_code="continuation_budget_exhausted",
                )
                continue
            observed_sessions = await agent_mail_service.observed_sessions_for_slot(
                db,
                item.owner_slot_id,
            )
            sessions = await agent_mail_service.nudgeable_sessions_for_slot(
                db,
                item.owner_slot_id,
            )
            owner_pane_ready = (
                len(observed_sessions) == 1
                and len(sessions) == 1
                and sessions[0].id == observed_sessions[0].id
                and sessions[0].member_id == owner.id
            )
            owner_authenticated = (
                await agent_mail_service.has_fresh_authenticated_mcp_session(
                    db,
                    member_id=owner.id,
                    preset_id=scope.preset_id,
                    slot_id=item.owner_slot_id,
                )
            )
            if not owner_pane_ready or not owner_authenticated:
                self._log_recovery_monitor(
                    item,
                    revision=None,
                    anchor=None,
                    now=now,
                    action="skip",
                    block_code="owner_session_unavailable",
                )
                continue
            if (
                item.continuation_nudged_at is not None
                and (
                    item.recovery_escalated_at is None
                    or item.continuation_nudged_at >= item.recovery_escalated_at
                )
                and now - item.continuation_nudged_at < recovery_nudge_cooldown
            ):
                self._log_recovery_monitor(
                    item,
                    revision=None,
                    anchor=item.continuation_nudged_at,
                    now=now,
                    action="skip",
                    block_code="recovery_nudge_cooldown",
                )
                continue
            try:
                token = await github_approval_service.github_read_token(scope)
                pull = await github_client.get_pull(
                    scope.repo_owner,
                    scope.repo_name,
                    item.pr_number,
                    token=token,
                )
            except Exception:
                logger.exception(
                    "Recovery monitor could not validate PR for work item %s",
                    item.id,
                )
                self._log_recovery_monitor(
                    item,
                    revision=None,
                    anchor=None,
                    now=now,
                    action="skip",
                    block_code="github_pr_lookup_failed",
                )
                continue
            if pull.get("state") != "open" or pull.get("merged_at") is not None:
                self._log_recovery_monitor(
                    item,
                    revision=None,
                    anchor=None,
                    now=now,
                    action="skip",
                    block_code="continuation_pr_not_open",
                )
                continue
            try:
                async with db.begin_nested():
                    await self._stage_recovery_proposal(db, item, owner.id, revision_count + 1)
            except Exception as error:
                if not db.is_active:
                    await recover_session(db, error)
                logger.warning(
                    "Recovery proposal delivery failed for work item %s (%s)",
                    item.id,
                    type(error).__name__,
                )
                self._log_recovery_monitor(
                    item,
                    revision=None,
                    anchor=item.recovery_escalated_at,
                    now=now,
                    action="skip",
                    block_code="recovery_proposal_delivery_failed",
                )
                continue
            # Keep Mail durable before waking the owner so a wake failure can be replayed.
            await db.commit()
            await agent_mail_service.auto_nudge_members(
                db,
                {owner.id},
                bypass_cooldown=True,
                nudge_prompt=(
                    "Albiex Synth City autonomous recovery: call "
                    "`synth_city_check_inbox(unread_only=False)` now, find the "
                    f"`Recovery proposal requested: issue #{item.issue_number}` "
                    f"message for work item {item.id}, and execute that instruction "
                    "now. Perform read-only diagnosis and call "
                    "`synth_city_request_continuation` with the smallest bounded proposal. "
                    f"{PHASE_GUIDANCE} "
                    "Do not edit, build, push, release, retry, or report status or "
                    "completion before Leader approval. Stop after submitting the "
                    "proposal."
                ),
            )
            item.continuation_nudged_at = now
            item.updated_at = now
            await db.commit()
            self._log_recovery_monitor(
                item,
                revision=None,
                anchor=now,
                now=now,
                action="nudge_owner_proposal",
            )

    async def _stage_recovery_proposal(
        self, db: AsyncSession, item: GithubWorkItem, owner_id: int, proposal_number: int,
    ) -> None:
        escalation = item.recovery_escalated_at
        # Older rows have no escalation timestamp. Give that existing episode a
        # stable identity without reusing the old, ambiguous delivery key.
        episode = escalation.isoformat(timespec="microseconds") if escalation else "legacy"
        key = (
            f"github-recovery:{item.id}:{item.dispatch_nonce}:proposal:{proposal_number}:"
            f"escalation:{episode}:owner:{owner_id}"
        )
        identity = {
            "kind": "github_dispatch_recovery_proposal_requested",
            "work_item_id": item.id,
            "issue_number": item.issue_number,
            "pr_number": item.pr_number,
            "dispatch_nonce": item.dispatch_nonce,
        }
        existing = await db.scalar(select(MailMessage).where(
            MailMessage.delivery_key == key,
            MailMessage.kind == "message",
            MailMessage.sender_type == "system",
            MailMessage.recipient_member_id == owner_id,
        ))
        if existing and all((existing.payload or {}).get(name) == value for name, value in identity.items()):
            # A poll may update the item's evidence while its first proposal is still current.
            return
        await agent_mail_service.send_message(
            db,
            MailMessageCreate(
                kind="message",
                recipient_member_id=owner_id,
                subject=f"Recovery proposal requested: issue #{item.issue_number}",
                body_markdown=(
                    f"Work item {item.id} is preserving PR #{item.pr_number}, its "
                    "workspace, branch, owner, nonce, and history after escalation "
                    f"`{item.escalation_reason}`. Perform read-only diagnosis first. "
                    "Do not edit, build, push, or report completion yet. Then call "
                    "`synth_city_request_continuation` with the smallest exact paths, actions, "
                    "commands, execution target, failed-head budget, and tool fallbacks "
                    f"needed for the next step. {PHASE_GUIDANCE} Wait for Leader approval "
                    "and acknowledge the delivered revision before acting."
                ),
                payload={
                    **identity,
                    "failure_evidence": {
                        "escalation_reason": item.escalation_reason,
                        "status_note": item.status_note,
                        "retry_count": item.retry_count,
                        "diagnostic_retry_count": item.diagnostic_retry_count,
                        "last_verified_sha": item.last_verified_sha,
                        "diagnostic_last_verified_sha": item.diagnostic_last_verified_sha,
                    },
                },
            ),
            auto_nudge=False,
            commit=False,
            delivery_key=key,
        )

    async def _reconcile_revision_exhaustion(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        *,
        now: datetime,
    ) -> bool:
        """Reclassify legacy local exhaustion only when the attempt can continue."""
        if (
            item.escalation_reason != "continuation_budget_exhausted"
            or item.attempt_phase != "implementation"
            or item.active_scope_revision <= 0
            or not item.dispatch_nonce
        ):
            return False
        revision_count, failed_head_count = (
            await github_approval_service.continuation_budget_usage(
                db,
                item.id,
                item.dispatch_nonce,
            )
        )
        if (
            revision_count >= scope.max_continuation_revisions
            or failed_head_count >= scope.max_continuation_failed_heads
        ):
            return False
        exhausted_implementation_revision = exists(
            select(GithubAttemptScopeRevision.id).where(
                GithubAttemptScopeRevision.work_item_id == item.id,
                GithubAttemptScopeRevision.dispatch_nonce == item.dispatch_nonce,
                GithubAttemptScopeRevision.revision == item.active_scope_revision,
                GithubAttemptScopeRevision.phase == "implementation",
                GithubAttemptScopeRevision.status == "exhausted",
                GithubAttemptScopeRevision.failed_head_count
                >= GithubAttemptScopeRevision.max_failed_heads,
            )
        )
        result = await db.execute(
            update(GithubWorkItem)
            .where(
                GithubWorkItem.id == item.id,
                GithubWorkItem.dispatch_status == "escalated",
                GithubWorkItem.escalation_reason == "continuation_budget_exhausted",
                GithubWorkItem.attempt_phase == "implementation",
                GithubWorkItem.active_scope_revision == item.active_scope_revision,
                exhausted_implementation_revision,
            )
            .values(
                escalation_reason="continuation_revision_exhausted",
                recovery_escalated_at=now,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            return False
        item.escalation_reason = "continuation_revision_exhausted"
        item.recovery_escalated_at = now
        item.updated_at = now
        await db.commit()
        return True

    async def _brief_delivered(self, db: AsyncSession, item: GithubWorkItem) -> bool:
        """Return whether this attempt's brief reached its owner."""
        workspace = await github_workspace_service.get_leased_workspace(db, item.id)
        if workspace is not None and workspace.lease_last_owner_contact_at is not None:
            return True
        if item.brief_message_id is None:
            return False
        member = await self._owner_member(db, item)
        if member is None:
            return False
        receipt = (
            await db.execute(
                select(MailReceipt).where(
                    MailReceipt.message_id == item.brief_message_id,
                    MailReceipt.member_id == member.id,
                )
            )
        ).scalar_one_or_none()
        return receipt is not None and receipt.read_at is not None

    @staticmethod
    def lease_must_end() -> ColumnElement[bool]:
        """A stopped item, or an unstarted one whose release failed. Another pending item keeps its lease in silence."""
        return or_(
            and_(GithubWorkItem.dispatch_status.in_(_RELEASABLE_STATUSES), ~retained_review_stop()),
            and_(GithubWorkItem.dispatch_status == "pending", GithubWorkItem.pending_reason == WORKSPACE_NOT_RELEASED),
        )

    @staticmethod
    def release_reminder_needed(scope, item) -> bool:
        """For an item of ``lease_must_end``. A reminder never changes attempt or lease authority."""
        return not (
            scope.continuation_enabled
            and item.dispatch_status == "escalated"
            and item.escalation_reason in continuation_reasons(scope)
            and item.pr_number is not None
            and item.owner_slot_id is not None
            and item.dispatch_nonce is not None
            and item.retry_requested_at is None
        )

    async def remind_held_leases(
        self, db: AsyncSession, scope: TeamGithubScope
    ) -> int:
        """Send at most four release reminders per lease, with growing delays."""
        from app.services.github_coordination_service import hold_code
        from app.services import factory_audit_service as audit

        if hold_code():
            return 0
        now = datetime.utcnow()
        scope_id = scope.id
        scope_enabled = scope.enabled
        autonomy = await db.scalar(select(AgentTeamPreset.autonomy_enabled).where(
            AgentTeamPreset.id == scope.preset_id))
        held = (await db.scalars(select(GithubWorkspace.id).join(
            GithubWorkItem, GithubWorkspace.leased_item_id == GithubWorkItem.id,
        ).where(GithubWorkspace.scope_id == scope_id, self.lease_must_end(),
        ).order_by(GithubWorkspace.id))).all()
        reminded = 0
        for workspace_id in held:
            # Rollback can expire earlier rows. Read each candidate afresh.
            scope = await db.get(TeamGithubScope, scope_id, populate_existing=True)
            if scope is None or scope.enabled != scope_enabled:
                continue
            pair = (await db.execute(select(GithubWorkspace, GithubWorkItem).join(
                GithubWorkItem, GithubWorkspace.leased_item_id == GithubWorkItem.id,
            ).where(GithubWorkspace.id == workspace_id, GithubWorkspace.scope_id == scope_id,
                GithubWorkItem.scope_id == scope_id, self.lease_must_end(),
            ).execution_options(populate_existing=True))).one_or_none()
            if pair is None:
                continue
            workspace, item = pair
            count = workspace.lease_release_reminder_count
            if count < 0 or count >= LEASE_RELEASE_REMINDER_CAP or not self.release_reminder_needed(scope, item):
                continue
            preset = await db.get(AgentTeamPreset, scope.preset_id, populate_existing=True)
            if preset is None:
                continue
            _, grace = owner_contact_windows(preset)
            delay = release_reminder_delay(grace, count)
            if (workspace.lease_release_reminded_at is not None
                and now - workspace.lease_release_reminded_at < timedelta(seconds=delay)):
                continue
            member = await self._owner_member(db, item)
            if member is None:
                continue
            recipient_id = member.id
            number, item_id = item.issue_number, item.id
            first_at = workspace.lease_release_reminder_started_at or now
            held_since = workspace.leased_at or first_at
            held_seconds = max(0, int((now - held_since).total_seconds()))
            previous_at = workspace.lease_release_reminded_at
            # Bind the reservation to the observed lease and owner. A concurrent
            # release, handoff or reminder must defeat this conditional write.
            identity = [
                GithubWorkspace.id == workspace.id,
                GithubWorkspace.scope_id == scope.id,
                GithubWorkspace.leased_item_id == item.id,
                GithubWorkspace.lease_token == workspace.lease_token,
                _identity_value_clause(GithubWorkspace.leased_at, workspace.leased_at),
                GithubWorkspace.lease_release_reminder_count == count,
                _identity_value_clause(GithubWorkspace.lease_release_reminded_at, previous_at),
                exists(select(GithubWorkItem.id).where(
                    GithubWorkItem.id == item.id, GithubWorkItem.scope_id == scope.id,
                    GithubWorkItem.dispatch_status == item.dispatch_status,
                    GithubWorkItem.pending_reason == item.pending_reason,
                    GithubWorkItem.owner_slot_id == item.owner_slot_id,
                    GithubWorkItem.dispatch_nonce == item.dispatch_nonce,
                    GithubWorkItem.pr_number == item.pr_number,
                    GithubWorkItem.active_scope_revision == item.active_scope_revision,
                    GithubWorkItem.attempt_phase == item.attempt_phase,
                    _identity_value_clause(GithubWorkItem.created_at, item.created_at),
                    GithubWorkItem.escalation_reason == item.escalation_reason,
                    _identity_value_clause(GithubWorkItem.retry_requested_at, item.retry_requested_at),
                )),
                exists(select(TeamGithubScope.id).where(
                    TeamGithubScope.id == scope.id,
                    TeamGithubScope.enabled == scope.enabled,
                    TeamGithubScope.continuation_enabled == scope.continuation_enabled,
                    exists(select(AgentTeamPreset.id).where(
                        AgentTeamPreset.id == TeamGithubScope.preset_id,
                        AgentTeamPreset.id == preset.id,
                        AgentTeamPreset.autonomy_enabled == autonomy,
                        AgentTeamPreset.github_nudge_grace_seconds == preset.github_nudge_grace_seconds,
                    )),
                )),
            ]
            urgency = ("\n\nA re-dispatch of this issue is queued behind this release.\n"
                       "It cannot start until you release the workspace."
                       if item.retry_requested_at is not None else "")
            # The only pending items of lease_must_end: the factory repeats their release.
            retrying = item.dispatch_status == "pending"
            body = (
                f"Reminder {count + 1} of {LEASE_RELEASE_REMINDER_CAP}.\n\n"
                f"Issue #{number} has not started, and Albiex Synth City could not release its workspace.\n"
                "Albiex Synth City tries again by itself. You do not need to release anything.\n"
                "Work on this issue must wait until you receive a new assignment for it."
            ) if retrying else (
                f"Reminder {count + 1} of {LEASE_RELEASE_REMINDER_CAP}.\n\n"
                f"Issue #{number} is `{item.dispatch_status}` and still holds its workspace.\n"
                "Commit and push the work you need to keep.\n"
                f"Call `synth_city_get_work_item_context(work_item_id={item_id})` for the current lease context.\n"
                "Use its lease token with `synth_city_report_dispatch_status` and status `workspace_released`.\n"
                "Keep the lease token private."
                + urgency
            )
            # End the read snapshot before acquiring SQLite's writer. The
            # conditional reservation, Mail and cap event commit together.
            await db.commit()
            if hold_code():
                continue
            try:
                reserved = await db.execute(update(GithubWorkspace).where(*identity).values(
                    lease_release_reminder_count=count + 1,
                    lease_release_reminder_started_at=first_at,
                    lease_release_reminded_at=now, updated_at=now,
                ).execution_options(synchronize_session=False))
                if reserved.rowcount != 1:
                    await db.rollback()
                    continue
                message = await agent_mail_service.send_message(db, MailMessageCreate(
                    kind="message", recipient_member_id=recipient_id,
                    subject=f"Release {'retrying' if retrying else 'needed'}: issue #{number}", body_markdown=body,
                    payload={"kind": "github_lease_release_reminder", "work_item_id": item_id,
                             "issue_number": number, "reminder_count": count + 1,
                             "reminder_cap": LEASE_RELEASE_REMINDER_CAP},
                ), auto_nudge=False, commit=False)
                if count + 1 == LEASE_RELEASE_REMINDER_CAP:
                    await audit.record_event(db, event_kind="lease_reminder_capped",
                        source="github_dispatch_service.remind_held_leases", occurred_at=now,
                        actor=audit.derive_actor(actor_kind="scheduler", scheduler="github_dispatch_scheduler"),
                        scope_id=scope.id, item_id=item_id, team_slot_id=item.owner_slot_id,
                        action_outcome="notification_stopped",
                        after_values={"reminder_count": count + 1,
                                      "reminder_cap": LEASE_RELEASE_REMINDER_CAP,
                                      "lease_held_seconds": held_seconds},
                        sanitized_reason="Four release reminders sent. Further reminders stopped. Lease authority is unchanged.")
                await db.commit()
            except BaseException:
                await db.rollback()
                raise
            await db.refresh(workspace)
            reminded += 1
            await agent_mail_service.auto_nudge_members(db, [recipient_id], message_ids=[message.id])
        return reminded

    def _within_registration_grace(self, item: GithubWorkItem) -> bool:
        grace_started_at = item.dispatched_at or item.updated_at or item.created_at
        grace_age = datetime.utcnow() - grace_started_at
        return grace_age < timedelta(seconds=settings.github_owner_registration_grace_seconds)

    def _ack_satisfied(self, item: GithubWorkItem) -> bool:
        if item.pr_number is not None:
            return True
        if item.ack_received_at is None:
            return False
        if (
            item.dispatched_at is not None
            and item.ack_received_at < item.dispatched_at
        ):
            return False
        return True

    def _ack_deadline_seconds(self, item: GithubWorkItem, preset: AgentTeamPreset | None = None,
                              *, maximum: bool = False) -> int:
        field = "leader_ack_max_wait_seconds" if maximum else "leader_ack_timeout_seconds"
        base = getattr(preset, field, None) if preset is not None else None
        if base is None:
            base = getattr(settings, "github_" + field)
        if item.issue_type == "design":
            return base * settings.github_design_ack_multiplier
        return base

    async def _leader_is_active(self, db: AsyncSession, preset_id: int,
                                member_id: int, slot_id: int, fresh_seconds: int,
                                *, fence: list) -> bool:
        """Bounded, read-only native/MCP evidence; never use display projections."""
        from app.services import agent_activity_service as activity
        from app.utils.peer_process import pane_is_alive_strict

        try:
            inputs = await activity._team_inputs(db, preset_id, max_rows=128)
            entry = next((row for row in inputs if row[0] == slot_id), None)
            if entry is None or len(entry[3]) != 1 or entry[4]:
                return False
            binding = entry[3][0]
            sessions = list((await db.scalars(select(MailAgentSession).where(
                MailAgentSession.member_id == member_id,
                MailAgentSession.team_preset_id == preset_id,
                MailAgentSession.team_slot_id == slot_id,
                MailAgentSession.provider == entry[1],
                MailAgentSession.source == "mcp", MailAgentSession.closed_at.is_(None),
                MailAgentSession.mailbox_status == "connected",
                MailAgentSession.capability_token_hash.is_not(None),
                MailAgentSession.bound_pane_pid == binding.pane_pid,
                MailAgentSession.bound_pane_proc_start == binding.pane_start,
                MailAgentSession.cwd == binding.cwd,
            ).limit(2).execution_options(populate_existing=True))).all())
            if len(sessions) != 1:
                return False
            session = sessions[0]
            session_identity = (session.id, session.last_seen_at, session.capability_token_hash)
            now = datetime.utcnow()
            observed = await asyncio.wait_for(activity._bounded_native_read(
                preset_id, ("leader", entry), lambda: activity._observe(*entry, now.replace(tzinfo=timezone.utc)),
            ), timeout=2.0)
            refreshed = await activity._team_inputs(db, preset_id, max_rows=128)
            if next((row for row in refreshed if row[0] == slot_id), None) != entry:
                return False
            await db.refresh(session)
            if session_identity != (session.id, session.last_seen_at, session.capability_token_hash):
                return False
            if pane_is_alive_strict(binding.pane_pid, binding.pane_start) is not True:
                return False
            # A provider refusal is not a wait on someone else: the Leader stays ordinary idle (#1091).
            waiting = (observed.waiting_input is not None
                       and activity.counts_as_external_wait(observed.waiting_input.reason))
            if waiting or observed.state == "stopped":
                return False
            recent = now - timedelta(seconds=fresh_seconds) <= session.last_seen_at <= now
            observed_at = observed.observed_at
            if observed_at is not None and observed_at.tzinfo is not None:
                observed_at = observed_at.astimezone(timezone.utc).replace(tzinfo=None)
            native = observed.state == "working" and observed_at is not None and observed_at <= now
            if not (native or recent):
                return False
            # The final write also fences the authenticated process and registration.
            fence.extend([
                exists(select(AgentPaneBinding.id).where(
                    AgentPaneBinding.id == binding.binding_id,
                    AgentPaneBinding.preset_id == preset_id, AgentPaneBinding.slot_id == slot_id,
                    AgentPaneBinding.pane_pid == binding.pane_pid,
                    AgentPaneBinding.pane_proc_start == binding.pane_start)),
                ~exists(select(MailPaneLifecycle.pane_pid).where(
                    MailPaneLifecycle.pane_pid == binding.pane_pid,
                    MailPaneLifecycle.pane_proc_start == binding.pane_start,
                    MailPaneLifecycle.retired_at.is_not(None))),
                exists(select(MailAgentSession.id).where(
                    MailAgentSession.id == session.id, MailAgentSession.member_id == member_id,
                    MailAgentSession.team_preset_id == preset_id, MailAgentSession.team_slot_id == slot_id,
                    MailAgentSession.source == "mcp", MailAgentSession.provider == entry[1],
                    MailAgentSession.closed_at.is_(None), MailAgentSession.mailbox_status == "connected",
                    MailAgentSession.bound_pane_pid == binding.pane_pid,
                    MailAgentSession.bound_pane_proc_start == binding.pane_start,
                    MailAgentSession.cwd == binding.cwd,
                    MailAgentSession.capability_token_hash == session_identity[2])),
            ])
            return True
        except (ValueError, OSError, TimeoutError):
            return False

    async def _monitor_leader_ack(self, db: AsyncSession, scope: TeamGithubScope,
                                  item: GithubWorkItem, leader: AgentTeamSlot,
                                  request: GithubApprovalRequest) -> None:
        from app.services.github_coordination_service import hold_code
        from app.services.host_time_away import time_away
        from app.services.native_owner_contact import contact_context, refresh_contact_context
        from app.services.operations_health_service import record_uncovered_notice

        if hold_code() or time_away.timers_wait(scope.preset_id):
            return
        await db.refresh(scope)
        preset = await db.get(AgentTeamPreset, scope.preset_id, populate_existing=True)
        if (preset is None or not preset.autonomy_enabled or not scope.enabled
                or not leader.enabled or preset.leader_slot_id != leader.id):
            return
        initial = self._ack_deadline_seconds(item, preset)
        maximum = max(initial, self._ack_deadline_seconds(item, preset, maximum=True))
        now = datetime.utcnow()
        elapsed = (now - request.created_at).total_seconds()
        if elapsed < initial:
            return
        preset_fields = ("leader_slot_id", "supervisor_actor_id", "autonomy_enabled",
                         "leader_ack_timeout_seconds", "leader_ack_max_wait_seconds", "github_nudge_grace_seconds")
        expected_preset = tuple(getattr(preset, field) for field in preset_fields)
        expected_scope = (scope.enabled, scope.preset_id)
        expected_leader = (leader.enabled, leader.provider, dict(leader.launch_options or {}))
        expected_item = _item_identity(item)
        expected_request = (request.id, request.created_at, request.request_fingerprint)
        workspace = await github_workspace_service.get_leased_workspace(db, item.id)
        expected_contact = contact_context(item, workspace)
        fence = []
        active = False
        if elapsed < maximum and request.leader_activity_extended_at is None:
            active = await self._leader_is_active(db, preset.id, request.leader_member_id,
                                                  leader.id, initial, fence=fence)
        if not await refresh_contact_context(db, item, workspace, None, expected_contact):
            return
        await db.refresh(preset)
        await db.refresh(scope)
        await db.refresh(leader)
        current = await github_approval_service.pending_initial_for_attempt(db, item)
        if (hold_code() or not preset.autonomy_enabled or not scope.enabled
                or _item_identity(item) != expected_item
                or tuple(getattr(preset, field) for field in preset_fields) != expected_preset
                or (scope.enabled, scope.preset_id) != expected_scope
                or (leader.enabled, leader.provider, leader.launch_options or {}) != expected_leader
                or current is None
                or (current.id, current.created_at, current.request_fingerprint) != expected_request):
            return
        request = current
        # Acquire the item write fence before changing request state or sending Mail.
        guard = [
            _item_identity_clause(expected_item),
            GithubWorkItem.approval_round_count == request.approval_round,
            GithubWorkItem.active_scope_revision == 0, GithubWorkItem.pr_number.is_(None),
            GithubWorkItem.ack_received_at == item.ack_received_at,
            GithubWorkItem.last_nudge_at == item.last_nudge_at,
            exists(select(AgentTeamPreset.id).where(AgentTeamPreset.id == preset.id,
                AgentTeamPreset.autonomy_enabled.is_(True), *(
                _identity_value_clause(getattr(AgentTeamPreset, field), value)
                for field, value in zip(preset_fields, expected_preset)))),
            exists(select(TeamGithubScope.id).where(TeamGithubScope.id == scope.id,
                TeamGithubScope.enabled.is_(True), TeamGithubScope.preset_id == expected_scope[1])),
            exists(select(AgentTeamSlot.id).where(AgentTeamSlot.id == leader.id,
                AgentTeamSlot.preset_id == preset.id, AgentTeamSlot.enabled == expected_leader[0],
                AgentTeamSlot.provider == expected_leader[1], same_value(AgentTeamSlot.launch_options, expected_leader[2]))),
            *fence,
        ]
        if workspace is not None:
            guard.append(exists(select(GithubWorkspace.id).where(
                GithubWorkspace.id == workspace.id, GithubWorkspace.leased_item_id == item.id,
                *(_identity_value_clause(getattr(GithubWorkspace, field), getattr(workspace, field))
                  for field in ("scope_id", "lease_token", "leased_at", "path", "leased_owner_pid",
                                "leased_owner_proc_start", "enabled")))))
        else:
            guard.append(~exists(select(GithubWorkspace.id).where(GithubWorkspace.leased_item_id == item.id)))
        locked = await db.execute(update(GithubWorkItem).where(*guard).values(
            updated_at=GithubWorkItem.updated_at).execution_options(synchronize_session=False))
        if locked.rowcount != 1 or hold_code() or time_away.timers_wait(scope.preset_id):
            return
        # The existing timeout CAS revalidates participants, round and pending status.
        reminded = request.leader_ack_reminded_at
        if reminded is None and item.last_nudge_at is not None and item.last_nudge_at >= request.created_at:
            reminded = item.last_nudge_at  # A pre-upgrade reminder already spent its grace.
        _, grace = owner_contact_windows(preset)
        if elapsed >= maximum or (reminded is not None and not active
                and request.leader_activity_extended_at is None
                and now - reminded > timedelta(seconds=grace)):
            await self.escalate(db, item, "leader_ack_timeout", initial_request=request)
            return
        conditions = (
            GithubApprovalRequest.id == request.id, GithubApprovalRequest.status == "pending",
            GithubApprovalRequest.work_item_id == item.id,
            GithubApprovalRequest.request_kind == "initial_plan", GithubApprovalRequest.scope_revision_id.is_(None),
            GithubApprovalRequest.dispatch_nonce == item.dispatch_nonce,
            GithubApprovalRequest.approval_round == item.approval_round_count,
            GithubApprovalRequest.created_at == expected_request[1],
            GithubApprovalRequest.request_fingerprint == expected_request[2],
            GithubApprovalRequest.owner_member_id == request.owner_member_id,
            GithubApprovalRequest.leader_member_id == request.leader_member_id,
        )
        if active and request.leader_activity_extended_at is None:
            await db.execute(update(GithubApprovalRequest).where(*conditions,
                GithubApprovalRequest.leader_activity_extended_at.is_(None)).values(
                    leader_activity_extended_at=now).execution_options(synchronize_session=False))
        claim = await db.execute(update(GithubApprovalRequest).where(*conditions,
            GithubApprovalRequest.leader_ack_reminded_at.is_(None)).values(
                leader_ack_reminded_at=reminded or now).execution_options(synchronize_session=False))
        if claim.rowcount != 1 or reminded is not None:
            return
        item.last_nudge_at = now
        message = await agent_mail_service.send_message(db, MailMessageCreate(
            recipient_member_id=request.leader_member_id, audience_type="member",
            audience_id=str(request.leader_member_id), subject=f"Ack needed: issue #{item.issue_number}",
            body_markdown=(f"The owner is waiting for your explicit plan decision on issue #{item.issue_number}. "
                f"Read the approval request, then call `synth_city_approve_work_item(work_item_id={item.id}, "
                f'dispatch_nonce="{item.dispatch_nonce}", decision="approved", reason=...)` '
                'or use `decision="rejected"`. '
                "Bound activity can preserve this pending request until its finite maximum; activity and prose do not approve work."),
            payload={"kind": "github_dispatch_ack_nudge", "work_item_id": item.id,
                     "issue_number": item.issue_number}),
            sender_type="system", commit=False, auto_nudge=False,
            delivery_key=f"leader-ack-reminder:{request.id}")
        if preset.supervisor_actor_id is not None:
            db.add(MailMessage(kind="message",
                audience_type="team_preset", audience_id=str(preset.id), subject="Leader approval waiting",
                body_markdown=(f"Issue #{item.issue_number} is waiting for an explicit Leader plan decision. "
                    "A reminder was sent. The request, builder lease and workspace remain intact during this soft wait. "
                    f"The initial window is {initial} seconds and the maximum is {maximum} seconds from the request; "
                    "inactive requests can expire after reminder grace. This notice grants no approval or recovery authority."),
                payload={"notice": "leader_ack_wait", "work_item_id": item.id,
                         "approval_request_id": request.id, "leader_slot_id": leader.id,
                         "supervisor_actor_id": preset.supervisor_actor_id},
                delivery_key=f"leader-ack-supervisor:{request.id}"))
        else:
            await record_uncovered_notice(db, preset.id, "leader_ack_wait")
        await db.commit()
        await agent_mail_service.auto_nudge_members(db, [request.leader_member_id], message_ids=[message.id])

    async def _nudge_owner_for_brief(
        self, db: AsyncSession, item: GithubWorkItem
    ) -> None:
        """Re-wake the owner without changing ack or idle timers."""
        item.brief_delivery_nudge_at = datetime.utcnow()
        item.brief_delivery_nudge_count = (item.brief_delivery_nudge_count or 0) + 1
        await self.notify_owner(
            db,
            item,
            subject=f"Unread dispatch brief: issue #{item.issue_number}",
            body_markdown=(
                f"You were assigned issue #{item.issue_number} ({item.issue_title}) "
                "but the brief is still unread. Call `synth_city_check_inbox` now and "
                "report your status."
            ),
            payload={
                "kind": "github_dispatch_brief_nudge",
                "work_item_id": item.id,
                "issue_number": item.issue_number,
            },
        )
        await db.commit()

    async def _nudge_owner_for_progress(
        self, db: AsyncSession, item: GithubWorkItem
    ) -> None:
        item.last_nudge_at = datetime.utcnow()
        await self.notify_owner(
            db,
            item,
            subject=f"Progress check: issue #{item.issue_number}",
            body_markdown=(
                f"No PR yet for issue #{item.issue_number} ({item.issue_title}). "
                "Are you still making progress? Reply or report your status. If you "
                "are blocked, report `blocked` so a human can help."
            ),
            payload={
                "kind": "github_dispatch_idle_nudge",
                "work_item_id": item.id,
                "issue_number": item.issue_number,
            },
        )
        await db.commit()

    async def escalate(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        reason: str,
        note: str | None = None,
        *,
        initial_request: GithubApprovalRequest | None = None,
    ) -> None:
        """Escalate, and commit it in one step with the open changes of the caller. The notice follows.

        An item that has changed since this session read it keeps its state. The caller's changes are then dropped too.
        """
        if self._already_escalated(item) or not await self._claim_as_read(db, item):
            return
        owner_may_be_active = (
            item.dispatch_status == "dispatched" and item.owner_slot_id is not None
        )
        if reason == "leader_ack_timeout" and initial_request is not None:
            if not await github_approval_service.supersede_initial_for_timeout(db, item, initial_request):
                await db.rollback()
                await db.refresh(item)
                return
        self._apply_escalation(item, reason, note)
        await db.commit()
        await self._notify_committed_escalation(db, item, reason, note, owner_may_be_active=owner_may_be_active)

    @staticmethod
    async def _claim_as_read(db: AsyncSession, item: GithubWorkItem, *also: str) -> bool:
        """Hold the item until the commit, if it is still the attempt that this session has read.

        ``also`` names more fields that must be unchanged.
        False: another writer has decided meanwhile. Then every open change of this session is dropped.
        """
        item_id = item.id
        try:
            await lock_terminal_transition(db, item, *also)
        except TerminalRevisionContextChanged as changed:
            await recover_session(db, changed, discard=True)
            logger.info("Work item %s changed after it was read; its escalation is dropped", item_id)
            return False
        return True

    async def abandon_by_operator(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        note: str,
        *,
        actor: dict,
    ) -> bool:
        """R07: the operator abandon action, its fact, then its broadcast.

        False: the item changed after the caller read it. Then nothing is saved or sent.

        The escalation and its audit fact commit together; an audit failure
        commits neither. The broadcast follows with its own notice fact. A
        notice failure records uncertainty and never replays the action.
        """
        from app.services import factory_audit_service as _audit

        owner_may_be_active = (
            item.dispatch_status == "dispatched" and item.owner_slot_id is not None
        )
        if not await self._claim_as_read(db, item):
            return False
        self._apply_escalation(item, "abandoned_by_operator", note, preserve_existing_reason=False)
        item_id, scope_id = item.id, item.scope_id
        operation = f"operator_escalation:item:{item_id}:at:{item.updated_at.isoformat()}"
        await _audit.record_event(
            db,
            event_kind="operator_escalation",
            source="agent_teams.abandon_github_work_item",
            occurred_at=datetime.utcnow(),
            actor=actor,
            scope_id=scope_id,
            item_id=item_id,
            after_values={"dispatch_status": "escalated"},
            action_outcome="applied",
            sanitized_reason=note,
            operation_id=operation,
            correlation_id=operation,
        )
        await db.commit()
        notice_fields = dict(
            event_kind="operator_escalation_notification",
            source="agent_teams.abandon_github_work_item",
            actor=actor, scope_id=scope_id, item_id=item_id,
            correlation_id=f"{operation}:notice")
        try:
            await self._send_escalation_broadcast(
                db, item, "abandoned_by_operator", note,
                owner_may_be_active=owner_may_be_active)
            await _audit.record_event(
                db, occurred_at=datetime.utcnow(), action_outcome="applied",
                sanitized_reason="abandon notice delivered",
                operation_id=f"{operation}:notice:applied", **notice_fields)
            await db.commit()
        except Exception as caught_error:
            await recover_session(db, caught_error)
            logger.exception("Failed to send the abandon notification for item %s", item_id)
            await _audit.record_observation(
                db, occurred_at=datetime.utcnow(), action_outcome="uncertain",
                sanitized_reason="abandon notice unsettled after the committed escalation",
                operation_id=f"{operation}:notice:uncertain", **notice_fields)
        return True

    async def escalate_without_notification(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        reason: str,
        note: str | None = None,
    ) -> None:
        """Persist an escalation whose contract explicitly forbids mail. A changed item stays as in ``escalate``."""
        if not await self._claim_as_read(db, item):
            return
        self._apply_escalation(item, reason, note, preserve_existing_reason=False)
        await db.commit()

    @staticmethod
    def _already_escalated(item: GithubWorkItem) -> bool:
        return item.dispatch_status == "escalated" and bool(item.escalation_reason)

    def _apply_escalation(
        self,
        item: GithubWorkItem,
        reason: str,
        note: str | None = None,
        *,
        preserve_existing_reason: bool = True,
    ) -> bool:
        if reason not in ESCALATION_REASONS:
            raise ValueError(f"undeclared escalation reason: {reason}")
        if preserve_existing_reason and self._already_escalated(item):
            return False
        item.dispatch_status = "escalated"
        item.escalation_reason = reason
        now = datetime.utcnow()
        item.recovery_escalated_at = now
        item.pending_reason = None
        if note is not None:
            item.status_note = note
        item.updated_at = now
        return True

    async def notify_owner(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        *,
        subject: str,
        body_markdown: str,
        payload: dict | None = None,
        delivery_key: str | None = None,
        commit: bool = True,
    ) -> tuple[int, int] | None:
        """Send Mail to the owner. With ``commit=False`` the caller commits, and then wakes the returned member for
        the returned message."""
        member = await self._owner_member(db, item)
        if member is None:
            return None
        from app.services.agent_mail_service import agent_mail_service

        if not commit:
            message = await agent_mail_service.send_message(db, MailMessageCreate(
                kind="message", recipient_member_id=member.id, subject=subject, body_markdown=body_markdown,
                payload=payload), commit=False, auto_nudge=False, delivery_key=delivery_key)
            return member.id, message.id
        await agent_mail_service.send_direct_message(
            db,
            recipient_member_id=member.id,
            subject=subject,
            body_markdown=body_markdown,
            payload=payload,
            delivery_key=delivery_key,
        )
        return None

    async def notify_team(
        self,
        db: AsyncSession,
        *,
        item: GithubWorkItem,
        subject: str,
        body_markdown: str,
        payload: dict | None = None,
    ) -> None:
        from app.services.agent_mail_service import agent_mail_service

        await agent_mail_service.send_broadcast(
            db,
            audience_type="work_item",
            audience_id=str(item.id),
            subject=subject,
            body_markdown=body_markdown,
            payload=payload,
        )

    async def _send_escalation_notice(
        self, db: AsyncSession, item: GithubWorkItem, reason: str, note: str | None, *, owner_may_be_active: bool,
    ) -> None:
        await self._send_escalation_broadcast(db, item, reason, note, owner_may_be_active=owner_may_be_active)
        if reason == "dispatch_label_removed":
            await self._send_label_removed_owner_message(db, item)

    async def _send_escalation_broadcast(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        reason: str,
        note: str | None,
        *,
        owner_may_be_active: bool = False,
    ) -> None:
        scope = await db.get(TeamGithubScope, item.scope_id)
        repo = f"{scope.repo_owner}/{scope.repo_name}" if scope is not None else "unknown repo"
        lines = [
            f"Autonomous GitHub dispatch escalated issue #{item.issue_number}.",
            "",
            f"- Repo: {repo}",
            f"- Reason: {reason}",
            f"- Issue: {item.issue_title}",
        ]
        if item.issue_url:
            lines.append(f"- URL: {item.issue_url}")
        lines.extend([
            "", "Leader: call synth_city_get_operator_action_contexts for this preset.",
            "Publish the completed current-action record near the start of the main GitHub issue.",
            "State the reason, responsible person, exact action, evidence, and completion condition.",
            "Use the returned markers and existing authorized GitHub access. Preserve other issue facts and scopes.",
            "Do not leave the recovery instructions only in Mail. Missing details remain visible as Action details pending.",
            "Clear or supersede the record when recovery changes the request. The issue text grants no recovery authority.",
        ])
        if owner_may_be_active:
            lines.extend(
                [
                    "",
                    "- NOTE: this item's owner session may still be working. Do NOT "
                    "retry it — retrying clears any PR it has opened. Confirm with the "
                    "coordinator first.",
                ]
            )
        if note:
            lines.extend(["", note])
        await self.notify_team(
            db,
            item=item,
            subject=f"Autonomy escalation: {reason}",
            body_markdown="\n".join(lines),
            payload={
                "kind": "github_dispatch_escalation",
                "work_item_id": item.id,
                "issue_number": item.issue_number,
                "scope_id": item.scope_id,
                "reason": reason,
                "owner_may_be_active": owner_may_be_active,
            },
        )

    async def _send_label_removed_owner_message(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
    ) -> None:
        await self.notify_owner(
            db,
            item,
            subject="Dispatch label removed",
            body_markdown=(
                f"The triggering label was removed from issue #{item.issue_number}. "
                "A human wants this stopped or reconsidered. Finish or discard your "
                "current work at your discretion, but do not open or merge a PR without "
                "re-confirming with the team leader."
            ),
            payload={
                "kind": "github_dispatch_label_removed",
                "work_item_id": item.id,
                "issue_number": item.issue_number,
            },
        )

    async def notify_blocker_merged(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        preset_slots: list[AgentTeamSlot],
    ) -> None:
        preset = await db.get(AgentTeamPreset, scope.preset_id)
        leader = self._leader_slot(preset_slots, preset.leader_slot_id if preset else None)
        if leader is None:
            return
        member = await self._slot_member(db, leader.id)
        if member is None:
            return
        from app.services.agent_mail_service import agent_mail_service

        await agent_mail_service.send_direct_message(
            db,
            recipient_member_id=member.id,
            subject=f"Blocker merged: issue #{item.issue_number}",
            body_markdown=(f"Merged: issue #{item.issue_number}. The factory starts what was waiting for it "
                           "and names a stopped item that can be retried."),
            payload={
                "kind": "github_dispatch_blocker_merged",
                "issue_number": item.issue_number,
                "work_item_id": item.id,
                "scope_id": item.scope_id,
                "escalated_items": [],  # released clients and running agents read this key
            },
        )

    async def _owner_member(self, db: AsyncSession, item: GithubWorkItem) -> MailTeamMember | None:
        if item.owner_slot_id is None:
            return None
        return await self._slot_member(db, item.owner_slot_id)

    async def _slot_member(self, db: AsyncSession, slot_id: int) -> MailTeamMember | None:
        return (
            await db.execute(
                select(MailTeamMember)
                .where(MailTeamMember.team_slot_id == slot_id)
                .order_by(MailTeamMember.updated_at.desc(), MailTeamMember.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()


github_dispatch_service = GithubDispatchService()
