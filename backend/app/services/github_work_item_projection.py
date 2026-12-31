"""Shared legacy work-item projection and normalized bulk authority reads.

The extracted functions preserve the legacy wire contract. Factory responses
apply their separately reviewed field allowlist in factory_projection_service.
"""
from __future__ import annotations
from typing import NamedTuple
from fastapi import HTTPException
from pydantic import ValidationError
from app.services.factory_delivery_policy import effective_policy

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.database import GithubApprovalRequest, GithubAttemptScopeRevision, GithubWorkItem, GithubWorkspace, TeamGithubScope
from app.models.schemas import GithubWorkItemResponse, InitialPathComparison, WorkItemDisplayState
from app.services.github_approval_service import continuation_reasons
from app.services.github_dispatch_difficulty import project_issue_difficulty
from app.services.github_dispatch_service import HANDOFF_QUEUE_TTL, github_dispatch_service
from app.services.github_review_round_service import round_evidence
from app.services.github_effort_limit_service import approximate_minutes, effort_limit_service
from app.services.github_rate_limit_service import github_rate_limit_service
from app.services.github_work_item_disposition_service import load_deferred_displays, load_display_states
from app.services.github_workspace_readiness import work_item_workspace_wait_reason
from app.services import required_ci_attention


def work_item_path_comparison(item: GithubWorkItem) -> InitialPathComparison | None:
    """Read the last complete comparison if its observed head still applies."""
    readiness = item.initial_paths_readiness or {}
    if (item.active_scope_revision or item.pr_number is None or not isinstance(readiness, dict)
            or readiness.get("head") != item.verification_head_sha):
        return None
    data = readiness.get("comparison")
    if not isinstance(data, dict) or data.get("head_sha") != readiness.get("head") or data.get("base_sha") != readiness.get("base"):
        return None
    try:
        return InitialPathComparison.model_validate(data)
    except ValidationError:
        return None


def _work_item_status_note(item: GithubWorkItem) -> str | None:
    status = github_rate_limit_service.work_item_note(item.dispatch_status, item.status_note)
    readiness = item.initial_paths_readiness or {}
    if (item.active_scope_revision or item.dispatch_status not in {"verifying", "ready_for_review"}
            or readiness.get("head") != item.verification_head_sha):
        return status
    note = readiness.get("note")
    if note and note != status:
        return f"{note}\n{status}" if status else note
    return status


def _work_item_response(
    item: GithubWorkItem,
    scope: TeamGithubScope,
    workspace_path: str | None = None,
    *,
    active_revision: GithubAttemptScopeRevision | None = None,
    pending_approval: GithubApprovalRequest | None = None,
    pending_revision: GithubAttemptScopeRevision | None = None,
    continuation_revision_count: int = 0,
    continuation_failed_head_count: int = 0,
    display_state: WorkItemDisplayState | None = None,
) -> GithubWorkItemResponse:
    retry_eligibility = github_dispatch_service.retry_eligibility(
        item,
        pending_approval=pending_approval is not None,
    )
    current_revision = active_revision or pending_revision
    checkpoint_revision = pending_revision or active_revision
    if not scope.continuation_enabled:
        continuation_block_code = "continuation_disabled"
    elif pending_approval is not None:
        continuation_block_code = "approval_pending"
    elif pending_revision is not None and pending_revision.delivery_message_id is None:
        continuation_block_code = "continuation_delivery_pending"
    elif pending_revision is not None:
        continuation_block_code = "continuation_ack_required"
    elif active_revision is not None and active_revision.status == "active":
        continuation_block_code = None
    elif item.dispatch_status != "escalated":
        continuation_block_code = "continuation_not_escalated"
    elif item.escalation_reason not in continuation_reasons(scope):
        continuation_block_code = "continuation_reason_not_allowed"
    elif item.pr_number is None:
        continuation_block_code = "continuation_pr_required"
    elif workspace_path is None:
        continuation_block_code = "workspace_lease_required"
    elif (
        continuation_revision_count >= scope.max_continuation_revisions
        or continuation_failed_head_count >= scope.max_continuation_failed_heads
    ):
        continuation_block_code = "continuation_budget_exhausted"
    else:
        continuation_block_code = None
    handoff_expiry = item.handoff_expires_at if item.handoff_state == "queued" else None
    return GithubWorkItemResponse(
        id=item.id,
        scope_id=item.scope_id,
        delivery_policy=effective_policy(item, scope),
        delivery_policy_revision=item.delivery_policy_revision,
        repo_owner=scope.repo_owner,
        repo_name=scope.repo_name,
        issue_number=item.issue_number,
        issue_title=item.issue_title,
        issue_url=item.issue_url,
        github_updated_at=item.github_updated_at,
        issue_type=item.issue_type,
        difficulty_provenance=project_issue_difficulty(item),
        dispatch_status=item.dispatch_status,
        display_state=display_state,
        pending_reason=item.pending_reason,
        workspace_wait_reason=work_item_workspace_wait_reason(item),
        launch_id=item.launch_id,
        owner_slot_id=item.owner_slot_id,
        routing_method=item.routing_method,
        handoff_state=item.handoff_state,
        handoff_target_slot_id=item.handoff_target_slot_id,
        handoff_queued_at=handoff_expiry - HANDOFF_QUEUE_TTL if handoff_expiry else None,
        handoff_expires_at=handoff_expiry,
        approval_round_count=item.approval_round_count,
        ack_approver_member_id=item.ack_approver_member_id,
        ack_evidence_message_id=item.ack_evidence_message_id,
        dispatch_nonce=item.dispatch_nonce,
        ack_enforcement_epoch=item.ack_enforcement_epoch,
        ack_approval_round=item.ack_approval_round,
        dispatch_head_ref=item.dispatch_head_ref,
        pr_number=item.pr_number,
        retry_count=item.retry_count,
        review_rounds=round_evidence(item),
        last_verified_sha=item.last_verified_sha,
        retry_requested_at=item.retry_requested_at,
        escalation_reason=item.escalation_reason,
        status_note=_work_item_status_note(item),
        checks_unavailable_since=item.checks_unavailable_since,
        checks_unavailable_reason=(required_ci_attention.safe_reason(item.checks_unavailable_reason)
                                   if item.checks_unavailable_since is not None else None),
        required_ci_unreadable=required_ci_attention.signal(item),
        scope_default_effort_limit_minutes=(
            item.effort_limit_minutes if item.effort_estimate_minutes is None else None
        ),
        plan_estimate_minutes=item.effort_estimate_minutes,
        plan_limit_minutes=(
            effort_limit_service.plan_estimate_limit(scope) if item.effort_estimate_minutes is not None else None
        ),
        **dict(zip(("approximate_effort_used_minutes", "approximate_effort_left_minutes"),
                   approximate_minutes(item) or ())),
        auto_merged_at=item.auto_merged_at,
        active_scope_revision=item.active_scope_revision,
        active_scope_summary=(
            active_revision.summary if active_revision is not None else None
        ),
        active_scope_status=(
            active_revision.status if active_revision is not None else None
        ),
        pending_approval_request_id=(
            pending_approval.id if pending_approval is not None else None
        ),
        pending_approval_kind=(
            pending_approval.request_kind if pending_approval is not None else None
        ),
        pending_approval_status=(
            pending_approval.status if pending_approval is not None else None
        ),
        recovery_checkpoint_stage=(
            checkpoint_revision.recovery_checkpoint_stage
            if checkpoint_revision is not None
            and checkpoint_revision.status in {"proposed", "approved"}
            and item.dispatch_status == "escalated" else None
        ),
        pending_approval_request_message_id=(
            pending_approval.request_message_id if pending_approval is not None else None
        ),
        pending_approval_delivery_status=(
            ("linked" if pending_approval.request_message_id is not None else "delivery_pending")
            if pending_approval is not None else None
        ),
        attempt_phase=item.attempt_phase,
        diagnostic_retry_count=item.diagnostic_retry_count,
        diagnostic_last_verified_sha=item.diagnostic_last_verified_sha,
        revision_failed_head_count=(
            current_revision.failed_head_count
            if current_revision is not None
            else None
        ),
        revision_failed_head_budget=(
            current_revision.max_failed_heads if current_revision is not None else None
        ),
        revision_approved_at=(
            current_revision.approved_at if current_revision is not None else None
        ),
        revision_delivered_at=(
            current_revision.delivered_at if current_revision is not None else None
        ),
        revision_acknowledged_at=(
            current_revision.acknowledged_at if current_revision is not None else None
        ),
        continuation_block_code=continuation_block_code,
        retry_allowed=retry_eligibility.allowed,
        retry_block_code=retry_eligibility.block_code,
        continuation_nudged_at=item.continuation_nudged_at,
        continuation_activated_at=item.continuation_activated_at,
        workspace_path=workspace_path,
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


class _WorkItemAuthorityProjection(NamedTuple):
    active_revision: GithubAttemptScopeRevision | None
    pending_approval: GithubApprovalRequest | None
    pending_revision: GithubAttemptScopeRevision | None
    approved_continuation: GithubAttemptScopeRevision | None
    revision_count: int
    failed_head_count: int
    display_state: WorkItemDisplayState | None


async def _load_work_item_authority(
    db: AsyncSession,
    items: list[GithubWorkItem],
) -> dict[int, _WorkItemAuthorityProjection]:
    if not items:
        return {}
    item_ids = [item.id for item in items]
    approvals = (
        await db.execute(
            select(GithubApprovalRequest).where(
                GithubApprovalRequest.work_item_id.in_(item_ids),
                GithubApprovalRequest.status == "pending",
            )
        )
    ).scalars().all()
    revisions = (
        await db.execute(
            select(GithubAttemptScopeRevision)
            .where(GithubAttemptScopeRevision.work_item_id.in_(item_ids))
            .order_by(
                GithubAttemptScopeRevision.work_item_id,
                GithubAttemptScopeRevision.revision.desc(),
            )
        )
    ).scalars().all()
    approval_by_item = {approval.work_item_id: approval for approval in approvals}
    revision_by_id = {revision.id: revision for revision in revisions}
    revision_by_attempt = {
        (revision.work_item_id, revision.dispatch_nonce, revision.revision): revision
        for revision in revisions
    }
    approved_by_attempt: dict[tuple[int, str], GithubAttemptScopeRevision] = {}
    revision_count_by_attempt: dict[tuple[int, str], int] = {}
    failed_head_count_by_attempt: dict[tuple[int, str], int] = {}
    for revision in revisions:
        attempt_key = (revision.work_item_id, revision.dispatch_nonce)
        revision_count_by_attempt[attempt_key] = (
            revision_count_by_attempt.get(attempt_key, 0) + 1
        )
        failed_head_count_by_attempt[attempt_key] = (
            failed_head_count_by_attempt.get(attempt_key, 0)
            + revision.failed_head_count
        )
        if revision.status == "approved":
            approved_by_attempt.setdefault(
                attempt_key,
                revision,
            )

    display_states = {**await load_display_states(db, items), **await load_deferred_displays(db, items)}

    projections: dict[int, _WorkItemAuthorityProjection] = {}
    for item in items:
        active_revision = None
        if item.dispatch_nonce is not None and item.active_scope_revision > 0:
            active_revision = revision_by_attempt.get(
                (item.id, item.dispatch_nonce, item.active_scope_revision)
            )
        approved = approved_by_attempt.get((item.id, item.dispatch_nonce)) if item.dispatch_nonce is not None else None
        # A settled baseline can remain selected while its successor awaits delivery.
        approved_continuation = (approved if approved is not None and approved.origin_kind == "continuation"
                                 and approved.revision > item.active_scope_revision else None)
        pending_approval = approval_by_item.get(item.id)
        pending_revision = None
        if (
            pending_approval is not None
            and pending_approval.scope_revision_id is not None
        ):
            pending_revision = revision_by_id.get(pending_approval.scope_revision_id)
        elif active_revision is None and item.dispatch_nonce is not None:
            pending_revision = approved
        projections[item.id] = _WorkItemAuthorityProjection(
            active_revision=active_revision,
            pending_approval=pending_approval,
            pending_revision=pending_revision,
            approved_continuation=approved_continuation,
            display_state=display_states.get(item.id),
            revision_count=(
                revision_count_by_attempt.get((item.id, item.dispatch_nonce), 0)
                if item.dispatch_nonce is not None
                else 0
            ),
            failed_head_count=(
                failed_head_count_by_attempt.get((item.id, item.dispatch_nonce), 0)
                if item.dispatch_nonce is not None
                else 0
            ),
        )
    return projections


async def _reload_work_item_response(
    db: AsyncSession,
    item_id: int,
) -> GithubWorkItemResponse:
    row = (
        await db.execute(
            select(GithubWorkItem, TeamGithubScope, GithubWorkspace.path)
            .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
            .outerjoin(GithubWorkspace, GithubWorkspace.leased_item_id == GithubWorkItem.id)
            .where(GithubWorkItem.id == item_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="GitHub work item not found")
    item, scope, workspace_path = row
    authority = (await _load_work_item_authority(db, [item]))[item.id]
    return _work_item_response(
        item,
        scope,
        workspace_path,
        active_revision=authority.active_revision,
        pending_approval=authority.pending_approval,
        pending_revision=authority.pending_revision,
        continuation_revision_count=authority.revision_count,
        continuation_failed_head_count=authority.failed_head_count,
        display_state=authority.display_state,
    )
