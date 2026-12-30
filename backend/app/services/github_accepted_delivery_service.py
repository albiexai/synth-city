"""Deliver a stopped implementation PR using the existing merge evidence gates."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import (
    AgentTeamPreset, GithubApprovalRequest, GithubHeadReview, GithubOwnerObservationPause, GithubWorkItem,
    TeamGithubScope,
)
from app.services import factory_audit_service as audit, github_merge_attempt_service as merge_attempts
from app.services.factory_delivery_policy import effective_policy, policy_context
from app.services.github_approval_service import GithubApprovalError
from app.services.github_check_history_service import observe_tracked_checks
from app.services.github_ci_watch_service import check_matrix
from app.services.github_client import GithubClient, GithubClientResponseError
from app.services.github_coordination_service import hold_code
from app.services.github_head_acceptance_service import gate_note
from app.services.github_terminal_revision_service import lock_terminal_transition
from app.services.github_verification_service import github_verification_service as verification
from app.services.team_directors_service import serialize_policy_write


@dataclass(frozen=True)
class DeliveryPolicy:
    require_autonomy: bool
    require_auto_merge_policy: bool
    source: str


ACCEPTED_DELIVERY = DeliveryPolicy(True, True, "factory_maintenance.merge_accepted_delivery")
RECOVERY_MERGE_DIRECTOR = DeliveryPolicy(False, False, "recovery_merge.director")
RECOVERY_MERGE_SUPERVISOR = DeliveryPolicy(False, True, "recovery_merge.supervisor")

ITEM_BINDING = (
    "scope_id", "dispatch_nonce", "dispatch_status", "launch_id", "owner_slot_id", "active_scope_revision",
    "attempt_phase", "pr_number", "dispatch_head_ref", "dispatch_base_ref", "handoff_state", "escalation_reason",
)
SCOPE_BINDING = ("preset_id", "repo_owner", "repo_name", "github_auth_mode", "merge_policy", "review_hold_label")


async def _check_authority(db: AsyncSession, item: GithubWorkItem, scope: TeamGithubScope, *,
                           claim: bool = False, policy: DeliveryPolicy = ACCEPTED_DELIVERY) -> None:
    if hold_code():
        raise GithubApprovalError("operator_hold")
    if (item.dispatch_status != "escalated" or item.attempt_phase != "implementation" or item.issue_type != "code"
            or not all((item.pr_number, item.dispatch_nonce, item.dispatch_head_ref, item.dispatch_base_ref))
            or item.handoff_state not in (None, "accepted")):
        raise GithubApprovalError("accepted_delivery_item_ineligible")
    team = select(AgentTeamPreset.autonomy_enabled).where(AgentTeamPreset.id == scope.preset_id)
    autonomy = await db.scalar(team.with_for_update() if claim else team)
    if autonomy is None or (policy.require_autonomy and not autonomy):
        raise GithubApprovalError("accepted_delivery_policy_blocked")
    if not scope.enabled:
        code = ("accepted_delivery_policy_blocked" if policy == ACCEPTED_DELIVERY
                else "recovery_merge_scope_disabled")
        raise GithubApprovalError(code)
    if policy.require_auto_merge_policy and scope.merge_policy != "auto":
        code = ("accepted_delivery_policy_blocked" if policy == ACCEPTED_DELIVERY
                else "recovery_merge_human_policy_supervisor")
        raise GithubApprovalError(code)
    if await db.scalar(select(GithubOwnerObservationPause.id).where(
        GithubOwnerObservationPause.work_item_id == item.id,
        GithubOwnerObservationPause.status.in_(("waiting", "paused")),
    ).limit(1)) is not None:
        raise GithubApprovalError("observation_pause_active")
    if await db.scalar(select(GithubApprovalRequest.id).where(
        GithubApprovalRequest.work_item_id == item.id, GithubApprovalRequest.status == "pending",
    ).limit(1)) is not None:
        raise GithubApprovalError("pending_approval_blocks_settlement")
    if await verification._approval_gate_reason(db, scope, item, (item.pr_number, item.dispatch_nonce, scope.id)):
        raise GithubApprovalError("accepted_delivery_approval_required")
    if await verification._auto_merge_budget_exhausted(db, scope):
        raise GithubApprovalError("auto_merge_cap_reached")


async def _check_acceptance(db: AsyncSession, item: GithubWorkItem, scope: TeamGithubScope, head: str) -> int | None:
    review = await db.scalar(select(GithubHeadReview).where(
        GithubHeadReview.work_item_id == item.id, GithubHeadReview.dispatch_nonce == item.dispatch_nonce,
        GithubHeadReview.pr_number == item.pr_number, GithubHeadReview.head_sha == head,
        GithubHeadReview.status == "active",
    ).order_by(GithubHeadReview.id.desc()).limit(1).execution_options(populate_existing=True))
    if ((review is not None and review.scope_revision != item.active_scope_revision)
            or await gate_note(db, scope, item, head) is not None):
        raise GithubApprovalError("current_accepted_review_required")
    return review.id if review is not None else None


async def _read_candidate(scope: TeamGithubScope, item: GithubWorkItem, client: GithubClient,
                          head: str, expected_base: str, pr_number: int) -> dict:
    pull = await client.get_pull(scope.repo_owner, scope.repo_name, pr_number)
    if verification._pull_number(pull) != item.pr_number or verification._classify_pull(pull) != "open":
        raise GithubApprovalError("accepted_delivery_pr_ineligible")
    try:
        verification._verify_pull_identity(pull, scope, item, expected_base=expected_base)
    except ValueError:
        raise GithubApprovalError("accepted_delivery_pr_ineligible") from None
    if verification._head_sha(pull) != head:
        raise GithubApprovalError("revision_review_head_changed")
    if (verification._draft_readiness_note(item, pull) is not None
            or pull.get("mergeable_state") == "blocked"
            or await verification._review_hold_note(scope, item, client, pull) is not None):
        raise GithubApprovalError("accepted_delivery_pr_ineligible")
    return pull


async def merge_accepted_delivery(db: AsyncSession, item: GithubWorkItem, scope: TeamGithubScope,
                                  client: GithubClient, *, head: str, actor: dict) -> dict:
    """Use fresh exact-head evidence without opening, extending or spending an implementation revision."""
    async def no_authority_recheck(_db: AsyncSession) -> None:
        pass

    return await _merge_flow(
        db, item, scope, client, head=head, actor=actor, policy=ACCEPTED_DELIVERY,
        audit_kind="accepted_delivery_merge", authority_check=no_authority_recheck,
    )


async def _merge_flow(
    db: AsyncSession, item: GithubWorkItem, scope: TeamGithubScope, client: GithubClient, *,
    head: str, actor: dict, policy: DeliveryPolicy, audit_kind: str,
    authority_check: Callable[[AsyncSession], Awaitable[None]],
    reason: str = "Current acceptance and all required checks verified at the delivered head.",
    post_merge_evidence: Callable[[dict], Awaitable[dict]] | None = None,
) -> dict:
    pr_number, dispatch_base = item.pr_number, item.dispatch_base_ref
    if pr_number is None or dispatch_base is None:
        raise GithubApprovalError("accepted_delivery_item_ineligible")
    await _check_authority(db, item, scope, policy=policy)
    item_binding = tuple(getattr(item, name) for name in ITEM_BINDING)
    scope_binding = tuple(getattr(scope, name) for name in SCOPE_BINDING)
    item_policy = policy_context(item)
    check_policy = effective_policy(item, scope)
    if not check_policy.required_checks or any(check.app_slug != "github-actions" for check in check_policy.required_checks):
        raise GithubApprovalError("required_checks_not_successful")
    await _check_acceptance(db, item, scope, head)
    expected_base = await verification.normalize_base_ref(scope, client, token=None, base_ref=dispatch_base)
    pull = await _read_candidate(scope, item, client, head, expected_base, pr_number)
    paths = await verification._initial_merge_paths(db, item) if item.active_scope_revision == 0 else None
    base_sha = (pull.get("base") or {}).get("sha")
    if paths is not None and await verification._initial_path_hold(scope, client, base_sha, head, paths) is not None:
        raise GithubApprovalError("initial_plan_unverifiable")

    attempt_id = await merge_attempts.begin(db, scope_id=scope.id, item_id=item.id, pr_number=pr_number,
                                            head_sha=head, repository=f"{scope.repo_owner}/{scope.repo_name}")
    await db.commit()
    sent = False
    confirmed = False
    try:
        # Observe GitHub before taking the terminal writer. GitHub's merge API also compares the head atomically.
        checks = await observe_tracked_checks(db, scope, item, client, head, check_policy)
        if any(row["result"] != "success" for row in check_matrix(check_policy, checks, head)):
            raise GithubApprovalError("required_checks_not_successful")
        status = await client.get_combined_status_for_ref(scope.repo_owner, scope.repo_name, head)
        if verification._failed_status_contexts(status) or verification._pending_merge_checks([], status, head):
            raise GithubApprovalError("required_checks_not_successful")
        pull = await _read_candidate(scope, item, client, head, expected_base, pr_number)
        if paths is not None and (pull.get("base") or {}).get("sha") != base_sha:
            raise GithubApprovalError("initial_plan_unverifiable")

        if policy != ACCEPTED_DELIVERY:
            # Policy writes take this lock before team rows. The caller stays authorized
            # through the merge, even if a Director assignment is removed concurrently.
            await serialize_policy_write(db)
        await lock_terminal_transition(db, item)
        await db.refresh(item)
        await db.refresh(scope, with_for_update=True)
        if (tuple(getattr(item, name) for name in ITEM_BINDING) != item_binding
                or tuple(getattr(scope, name) for name in SCOPE_BINDING) != scope_binding
                or policy_context(item) != item_policy):
            raise GithubApprovalError("accepted_delivery_context_changed")
        await _check_authority(db, item, scope, claim=True, policy=policy)
        if item.active_scope_revision == 0 and await verification._initial_merge_paths(db, item) != paths:
            raise GithubApprovalError("initial_plan_unverifiable")
        review_id = await _check_acceptance(db, item, scope, head)
        await authority_check(db)
        if hold_code():
            raise GithubApprovalError("operator_hold")

        sent = True
        result = await client.merge_pull(scope.repo_owner, scope.repo_name, pr_number, expected_head_sha=head)
        merged = result.get("merged")
        if merged is False:
            raise GithubApprovalError("accepted_delivery_merge_refused")
        if merged is not True:
            raise GithubClientResponseError("GitHub merge response did not confirm an outcome")
        confirmed = True
        evidence = await post_merge_evidence(result) if post_merge_evidence is not None else {}
        await verification._mark_merged_with_fact(db, item, {**pull, **evidence}, source=policy.source)
        item.auto_merged_at = datetime.utcnow()
        await audit.record_event(
            db, event_kind=audit_kind, source=policy.source, occurred_at=datetime.utcnow(), actor=actor,
            item_id=item.id, action_outcome="applied", fact_source="github_actions_checks",
            before_values={"dispatch_status": "escalated"},
            after_values={"dispatch_status": "merged", "head_sha": head, "review_id": review_id,
                          "verdict": "accepted", **evidence},
            sanitized_reason=reason,
        )
        await merge_attempts.finish(db, attempt_id, merge_attempts.MERGED, None)
        await db.commit()
    except BaseException as exc:
        await db.rollback()
        if confirmed:
            outcome, reason = merge_attempts.MERGED, None
        elif isinstance(exc, GithubApprovalError):
            outcome, reason = merge_attempts.REFUSED, str(exc.detail)
        elif sent:
            outcome, reason = merge_attempts.outcome(exc)
        else:
            outcome, reason = merge_attempts.REFUSED, type(exc).__name__
        await merge_attempts.finish(db, attempt_id, outcome, reason)
        await db.commit()
        raise
    await verification._notify_blocker_merged(db, scope, item)
    return {"status": "merged", "pr_number": pr_number, "head_sha": head, **evidence}
