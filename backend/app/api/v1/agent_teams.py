"""Agent Team Preset endpoints."""
from __future__ import annotations

import asyncio
import hmac
import logging
import ipaddress
from datetime import datetime, timedelta, timezone
from string import Formatter
from typing import Literal, NamedTuple

import httpx

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from app.models.api_model import format_utc_time
from sqlalchemy import String, and_, cast, delete, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.api.v1.deps import (
    factory_read_visibility,
    mail_session,
    operator_audit_actor as _write_actor,
    route_authority_identity,
    route_mail_session,
    route_principal,
    operator_write_context,
    require_operator,
    require_session_slot,
    resolve_request_pane_detailed,
)
from app.api.v1.factory import _dependency_reader
from app.api.v1.read_authority import (
    ActorReadIdentity, ReadIdentity, read_identity, read_team_scope, require_agent_or_user,
    require_user_or_legacy_operator,
)
from app.config import settings
from app.database import get_db
from app.models.factory_schemas import AgentTeamSummaryResponse, GithubWorkItemListResponse, ListedGithubWorkItem, MaintainerAttention
from app.services.agent_team_summary_service import TeamSummaryBusy, agent_team_summary_service
from app.services.github_effort_limit_service import effort_limit_service
from app.services.principal import Principal
from app.models.database import (
    AgentTeamSlot,
    AgentTeamPreset,
    AgentPaneBinding,
    FactoryAuditEvent,
    GithubApprovalRequest,
    GithubAttemptScopeRevision,
    GithubHeadReview,
    GithubMilestoneWait,
    GithubWorkItem,
    GithubWorkspace,
    MailAgentSession,
    MailMessage,
    MailTeamMember,
    FactoryUser,
    InstallationAcknowledgement,
    TeamGithubScope,
)
from app.services.github_leader_recovery_service import (
    CancelRevisionRequest, FinalizeMergedLeaderRequest, ReleaseWorkspaceRequest, WorkspaceReleaseContext,
)
from app.services.github_end_stopped_item_service import EndStoppedItemRequest
from app.models.schemas import (
    IssueDifficultyProvenance,
    IssueDifficultyWrite,
    GithubScopeAmendmentCreate, GithubRevisionReviewCreate, GithubRevisionReviewWithdraw,
    GithubSubmittedRevisionEnd, GithubRevisionReviewResponse,
    GithubHeadReviewCreate, GithubHeadReviewResponse, GithubReviewBindingResponse,
    AgentTeamActivityResponse,
    AgentTeamCreateFromBridgeRequest,
    AgentTeamCreateFromMailRequest,
    AgentTeamDispatchPauseRequest,
    AgentTeamLaunchPlan,
    AgentTeamLaunchRequest,
    AgentTeamLaunchResult,
    AgentTeamLeaderUpdateRequest,
    AgentTeamPresetCreate,
    AgentTeamPresetListResponse,
    AgentTeamPresetResponse,
    AgentTeamPresetUpdate,
    AgentTeamSlotCreate,
    AgentTeamSlotReorderRequest,
    AgentTeamSlotUpdate,
    DispatchStatusReport,
    GithubActiveContinuationCancelRequest,
    GithubApprovalRequestResponse,
    GithubInitialApprovalCancelRequest,
    GithubRecoveryCheckpointReleaseRequest,
    GithubContinuationProposalCreate,
    GithubContinuationAckRequest,
    GithubContinuationRequestResponse,
    GithubScopeRevisionResponse,
    GithubDesignReviewSettings,
    GithubWorkItemAbandonRequest,
    GithubWorkItemContinuationResponse,
    GithubWorkItemResumeAttemptRequest,
    GithubWorkItemRetryRequest,
    GithubWorkItemResponse,
    GithubWorkspaceCreate,
    GithubCredentialRequest,
    GithubCredentialResponse,
    GithubWorkspaceForceReleaseRequest,
    GithubWorkspaceForceReleaseResponse,
    GithubWorkspaceListResponse,
    GithubWorkspaceReadinessResponse,
    GithubWorkspaceResponse,
    MailMessageCreate,
    RedactedGithubApprovalRequestResponse,
    TeamGithubScopeCreate,
    TeamGithubContinuationPolicyUpdate,
    TeamGithubScopeListResponse,
    TeamGithubScopeResponse,
    CONTINUABLE_ESCALATIONS,
    DEFAULT_HEAD_VERIFIER_ROLES,
    TeamGithubScopeSafetyBounds,
    TeamGithubScopeSettingsResponse,
    TeamGithubScopeUpdate,
    TeamWorkSettings,
    TeamWorkSettingsResponse,
    SupervisorBindingRequest,
    SupervisorReportObservation,
)
from app.services.agent_mail_service import (
    MailAuthorityError,
    MailDeliveryIntegrityError,
    agent_mail_service,
)
from app.services.agent_activity_service import observe_team
from app.services.repository_identity import confirmed_number, take_new_name
from app.services.sqlite_busy_retry import SqliteBusyExhausted, is_sqlite_busy, retry_when_busy
from app.services.github_approval_service import (
    ActiveCancellationNoticeError,
    continuation_reasons,
    GithubApprovalError,
    github_approval_service,
)
from app.services.github_dispatch_scheduler import github_dispatch_scheduler
from app.services.github_initial_approval_recovery import cancel_stranded_initial_approval
from app.services.github_dispatch_service import (
    HandoffExternalEffectError,
    ResumeAttemptError,
    _item_identity,
    dispatch_ref_contains_private_binding,
    github_dispatch_service,
)
from app.services.github_terminal_revision_service import TERMINAL_ITEMS, TerminalRevisionContextChanged


_CONTINUATION_POLICY_FIELDS = (
    "continuation_enabled",
    "max_continuation_revisions",
    "max_continuation_failed_heads",
    "max_failed_heads_per_revision",
    "max_scope_paths",
    "max_scope_commands",
)



def _session_actor(session) -> dict:
    """C08: an authenticated Mail session acts as its member and session.

    The member and session IDs come from the authenticated session row, never
    from request fields. A slot ID is not a session ID.
    """
    from app.services import factory_audit_service as _audit
    return _audit.derive_actor(
        actor_kind="member", member_id=session.member_id, session_id=session.id)


async def _observe_refusal(
    db,
    *,
    event_kind: str,
    source: str,
    actor: dict,
    code: str,
    team_preset_id: int | None = None,
    scope_id: int | None = None,
    item_id: int | None = None,
    revision_id: int | None = None,
    request_id: int | None = None,
    context_snapshot: dict | None = None,
) -> None:
    """C09: record a refused action with its actual resource context.

    The caller's refused transaction ends first. The refusal stands;
    observation failure never masks it and no action is ever replayed.
    """
    from app.services import factory_audit_service as _audit
    resource = ":".join(str(value) for value in (
        team_preset_id, scope_id, item_id, revision_id, request_id))
    await _audit.record_observation(
        db,
        event_kind=event_kind,
        source=source,
        occurred_at=datetime.now(timezone.utc),
        actor=actor,
        team_preset_id=team_preset_id,
        scope_id=scope_id,
        item_id=item_id,
        revision_id=revision_id,
        request_id=request_id,
        context_snapshot=context_snapshot,
        action_outcome="rejected",
        sanitized_reason=code,
        correlation_id=f"{event_kind}:rejected:{resource}:{code}",
    )


def _policy_event_snapshot(scope, request) -> dict:
    """C06: event-time identity and provider labels for a policy change.

    GitHub authentication mode is recorded as its own label and is never a
    harness provider. The configured harness provider is the event-time
    leader slot provider. The observed runtime provider stays null without
    runtime evidence. Creation times and non-secret identity are preserved.
    """
    configured_provider = None
    for attribute in ("provider", "harness_provider"):
        if hasattr(request, attribute) and getattr(request, attribute):
            configured_provider = getattr(request, attribute)
            break
    return {
        "github_auth_mode": scope.github_auth_mode,
        "configured_provider": configured_provider,
        "observed_runtime_provider": None,
        "repo_owner": scope.repo_owner,
        "repo_name": scope.repo_name,
        "scope_created_at": scope.created_at.isoformat() if scope.created_at else None,
        "scope_updated_at": scope.updated_at.isoformat() if scope.updated_at else None,
        "event_time_labels": ("github_auth_mode", "configured_provider",
                              "observed_runtime_provider", "repo_owner", "repo_name"),
    }


async def _observe_policy_rejection(db, code: str, *, scope_id: int | None, actor: dict) -> None:
    """C09: an optimistic-concurrency policy refusal with its scope."""
    await _observe_refusal(
        db,
        event_kind="policy_change",
        source="agent_teams.update_github_scope",
        actor=actor,
        code=code,
        scope_id=scope_id,
    )


async def _observe_resume_rejection(db, item_id: int, code: str, *, actor: dict) -> None:
    """C09: an operator resume refusal on the operator-protected route."""
    await _observe_refusal(
        db,
        event_kind="prepared_attempt_resume",
        source="agent_teams.resume_github_work_item_attempt",
        actor=actor,
        code=code,
        item_id=item_id,
    )


async def _record_notice(
    db,
    *,
    event_kind: str,
    source: str,
    actor: dict,
    scope_id: int | None,
    item_id: int,
    request_id: int | None,
    revision_id: int | None,
    outcome: str,
    reason: str,
) -> None:
    """C09: one notice fact per outcome; it never masks or replays the action."""
    from app.services import factory_audit_service as _audit
    operation_id = f"{event_kind}:request:{request_id}:{outcome}"
    try:
        await _audit.record_event(
            db,
            event_kind=event_kind,
            source=source,
            occurred_at=datetime.now(timezone.utc),
            actor=actor,
            scope_id=scope_id,
            item_id=item_id,
            revision_id=revision_id,
            request_id=request_id,
            action_outcome=outcome,
            sanitized_reason=reason,
            operation_id=operation_id,
            correlation_id=operation_id,
        )
        await db.commit()
    except Exception:
        await db.rollback()


_HANDOFF_ACCEPTANCE_CODES = (
    ("cannot accept a handoff targeted", "not_handoff_target"),
    ("handoff_target_below_difficulty", "handoff_target_below_difficulty"),
    ("is unavailable", "handoff_context_unavailable"),
    ("continuation authority changed", "handoff_authority_changed"),
    ("state changed before acceptance", "handoff_state_changed"),
    ("could not be restored", "identity_restore_failed"),
    ("identity update failed", "identity_update_failed"),
)


def _handoff_acceptance_code(message: str) -> str:
    """A fixed refusal code; raw exception text never enters the ledger."""
    for fragment, code in _HANDOFF_ACCEPTANCE_CODES:
        if fragment in message:
            return code
    return "handoff_acceptance_refused"


async def _observe_handoff_rejection(db, session, *, item_id: int, scope_id: int, code: str) -> None:
    """C08: an invalid member handoff is a member handoff refusal.

    It is neither an operator action nor a prepared-attempt resume.
    """
    await _observe_refusal(
        db,
        event_kind="handoff_reassignment",
        source="agent_teams.report_dispatch_status.handoff_initiated",
        actor=_session_actor(session),
        code=code,
        scope_id=scope_id,
        item_id=item_id,
    )
from app.services.github_client import GithubClientResponseError, github_client
from app.services.github_rate_limit_service import github_rate_limit_service
from app.services.github_app_auth_service import (
    GithubAppAuthError,
    GithubAppMintRejected,
    GithubAppNotInstalled,
    GithubAppUnconfigured,
    github_app_auth_service,
)
from app.services.github_workspace_readiness import WorkspaceReadinessLimitExceeded, read_workspace_readiness
from app.services.operations_health_service import operations_health_service
from app.services.other_factory_label_service import has_other_ready_label
from app.services.github_workspace_service import (
    _RELEASABLE_STATUSES,
    GithubWorkspaceCredentialRevokeError,
    GithubWorkspaceConfigError,
    GithubWorkspaceError,
    GithubWorkspaceResetError,
    github_workspace_service,
)
from app.services.github_verification_service import (
    ContinuationCompletionError,
    github_verification_service,
)
from app.services.agent_team_service import (
    TEAM_WORK_SETTINGS_AUDIT_SOURCE, PlanConflictError, TeamDeletionConflictError, agent_team_service,
)
from app.services.providers import get_providers
from app.services.providers.base import ProviderLaunchError

from app.services.github_work_item_projection import (
    _WorkItemAuthorityProjection,
    _load_work_item_authority,
    _reload_work_item_response,
    _work_item_response,
    _work_item_status_note,
    work_item_path_comparison,
)
from app.api.v1.factory_delivery import router as delivery_router
from app.services.factory_delivery_policy import scope_policy

from app.services.github_coordination_service import CoordinationError
from app.services.github_issue_difficulty_service import set_issue_difficulty
from app.services.team_directors_service import UserPolicyError
from app.services.work_dependencies import load_dependencies

router = APIRouter()


@router.get("/presets/{preset_id}/supervisor", response_model=SupervisorReportObservation,
            dependencies=[Depends(require_user_or_legacy_operator)])
async def read_supervisor(preset_id: int, db: AsyncSession = Depends(get_db)):
    from app.services.agent_team_supervisor_service import observe_supervisor
    observation = await observe_supervisor(db, preset_id)
    if observation is None:
        raise HTTPException(status_code=404, detail="supervisor_team_missing")
    return observation


class SupervisorViewWorkspace(BaseModel):
    """S3c: one workspace lease as a Supervisor may see it. No path, token, process or error text."""

    workspace_id: int
    scope_id: int
    state: Literal["leased", "available", "disabled"]
    item_id: int | None
    slot_id: int | None


class SupervisorViewAcceptance(BaseModel):
    """S3c: the exact-head verdict a Supervisor may see. No summary, evidence link or member ids."""

    item_id: int
    head_sha: str | None
    verdict: str | None
    verifier_slot_id: int | None
    recorded_at: datetime | None


async def _team_workspaces(db: AsyncSession, preset_id: int) -> list[tuple[GithubWorkspace, int | None]]:
    """This team's workspaces with the leased item's owner slot; never another team's."""
    rows = await db.execute(
        select(GithubWorkspace, GithubWorkItem.owner_slot_id)
        .join(TeamGithubScope, TeamGithubScope.id == GithubWorkspace.scope_id)
        .outerjoin(GithubWorkItem, GithubWorkItem.id == GithubWorkspace.leased_item_id)
        .where(TeamGithubScope.preset_id == preset_id)
        .order_by(GithubWorkspace.id)
    )
    return [(workspace, slot_id) for workspace, slot_id in rows.all()]


async def _team_work_item(db: AsyncSession, preset_id: int, item_id: int) -> GithubWorkItem | None:
    """The work item only if it belongs to this team; an admin read names the team too."""
    return await db.scalar(
        select(GithubWorkItem).join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
        .where(GithubWorkItem.id == item_id, TeamGithubScope.preset_id == preset_id)
    )


async def _current_head_review(db: AsyncSession, item: GithubWorkItem) -> GithubHeadReview | None:
    """The current attempt's latest active verdict only; an earlier attempt's review is history."""
    if not item.dispatch_nonce:
        return None
    return await db.scalar(
        select(GithubHeadReview).where(
            GithubHeadReview.work_item_id == item.id, GithubHeadReview.dispatch_nonce == item.dispatch_nonce,
            GithubHeadReview.status == "active",
        ).order_by(GithubHeadReview.created_at.desc(), GithubHeadReview.id.desc()).limit(1)
    )


@router.get("/presets/{preset_id}/supervisor-view/workspaces", response_model=list[SupervisorViewWorkspace],
            dependencies=[Depends(require_user_or_legacy_operator)])
async def supervisor_view_workspaces(preset_id: int, response: Response, db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    if await db.get(AgentTeamPreset, preset_id) is None:
        raise HTTPException(status_code=404, detail="preset_not_found")
    views = []
    for workspace, slot_id in await _team_workspaces(db, preset_id):
        leased = workspace.leased_item_id is not None
        state = "leased" if leased else "available" if workspace.enabled and workspace.dispatchable else "disabled"
        views.append(SupervisorViewWorkspace(
            workspace_id=workspace.id, scope_id=workspace.scope_id, state=state,
            item_id=workspace.leased_item_id, slot_id=slot_id if leased else None,
        ))
    return views


@router.get("/presets/{preset_id}/work-items/{item_id}/supervisor-view/acceptance",
            response_model=SupervisorViewAcceptance, dependencies=[Depends(require_user_or_legacy_operator)])
async def supervisor_view_acceptance(
    preset_id: int, item_id: int, response: Response, db: AsyncSession = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    item = await _team_work_item(db, preset_id, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="work_item_not_found")
    review = await _current_head_review(db, item)
    if review is None:
        return SupervisorViewAcceptance(item_id=item.id, head_sha=None, verdict=None, verifier_slot_id=None,
                                        recorded_at=None)
    slot_id = await db.scalar(select(MailTeamMember.team_slot_id).where(MailTeamMember.id == review.reviewer_member_id))
    return SupervisorViewAcceptance(item_id=item.id, head_sha=review.head_sha, verdict=review.verdict,
                                    verifier_slot_id=slot_id, recorded_at=review.created_at)


@router.put("/presets/{preset_id}/supervisor", response_model=SupervisorReportObservation)
async def update_supervisor(preset_id: int, request: SupervisorBindingRequest, http_request: Request,
                            db: AsyncSession = Depends(get_db),
                            write_context: dict | None = Depends(operator_write_context)):
    from app.services.agent_team_supervisor_service import bind_supervisor
    from app.services.supervisor_ownership import SupervisorOwnershipError, check_bind_owner, is_active_team_director
    from app.services.team_directors_service import serialize_policy_write

    try:
        principal = route_principal(http_request)
        if principal.credential == "session":
            # Finish the authentication touch before taking the user-policy lock.
            await db.commit()
        await serialize_policy_write(db)
        current = (await db.execute(select(AgentTeamPreset.supervisor_actor_id).where(
            AgentTeamPreset.id == preset_id,
        ))).one_or_none()
        if current is None:
            raise ValueError("supervisor_team_missing")
        if principal.credential == "session" and not await is_active_team_director(db, preset_id, principal.user_id):
            raise HTTPException(status_code=403, detail={"code": "not_team_director"})
        if request.actor_id is not None and request.actor_id != current.supervisor_actor_id:
            await check_bind_owner(db, request.actor_id, preset_id, principal)
        return await bind_supervisor(db, preset_id, actor_id=request.actor_id,
            grace_seconds=request.grace_seconds, set_grace="grace_seconds" in request.model_fields_set,
            expected_binding_version=request.expected_binding_version,
            expected_team_context_key=request.expected_team_context_key, recording_actor=_write_actor(write_context))
    except SupervisorOwnershipError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.code) from exc
    except ValueError as exc:
        code = str(exc)
        raise HTTPException(status_code=409 if code == "supervisor_binding_changed" else 404,
                            detail=code) from exc
router.include_router(delivery_router)

logger = logging.getLogger(__name__)

_WORKSPACE_CONFLICT_CODES = {
    "workspace_path_registered",
    "workspace_path_outside_root",
    "workspace_not_a_worktree",
    "workspace_is_primary",
    "workspace_dirty",
    "workspace_occupied",
    "workspace_leased",
    "workspace_reset_failed",
    "work_item_not_abandonable",
}


def _is_loopback_request(request: Request) -> bool:
    client = request.client
    if client is None:
        return False
    try:
        return ipaddress.ip_address(client.host).is_loopback
    except ValueError:
        return False


def _normalized_credential_repo(path: str) -> str:
    normalized = path[1:] if path.startswith("/") else path
    if normalized.endswith(".git"):
        normalized = normalized[:-4]
    return normalized


def _bad_request(exc: ValueError) -> HTTPException:
    if isinstance(exc, ProviderLaunchError):
        return HTTPException(
            status_code=422 if exc.block_code == "pi_platform_null" else 400,
            detail={"message": str(exc), "block_code": exc.block_code},
        )
    if isinstance(exc, UserPolicyError) and exc.status == 401:
        return HTTPException(status_code=401, detail=exc.detail)
    return HTTPException(status_code=400, detail=str(exc))


def _conflict(message: str, block_code: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={"message": message, "block_code": block_code},
    )


def _clean_required(value: str | None, label: str) -> str:
    text = (value or "").strip()
    if not text:
        raise ValueError(f"{label} is required")
    return text


def _clean_repo_part(value: str | None, label: str) -> str:
    text = _clean_required(value, label)
    if any(char.isspace() for char in text) or "/" in text:
        raise ValueError(f"{label} must not contain whitespace or slash")
    return text


def _clean_label(value: str | None, label: str) -> str:
    return _clean_required(value, label)


def _validate_template(
    value: str,
    *,
    label: str,
    allowed_fields: set[str],
    render_values: dict[str, object],
) -> str:
    try:
        for _, field_name, format_spec, conversion in Formatter().parse(value):
            if field_name is None:
                continue
            if (
                field_name not in allowed_fields
                or format_spec
                or conversion is not None
            ):
                raise ValueError
        value.format(**render_values)
    except (KeyError, IndexError, ValueError) as exc:
        allowed = ", ".join(f"{{{field}}}" for field in sorted(allowed_fields))
        raise ValueError(f"{label} may only use placeholders: {allowed}") from exc
    return value


def _scope_auth_configured(scope: TeamGithubScope) -> bool:
    app_configured = bool(
        settings.github_app_id
        and settings.github_app_private_key_path
        and settings.github_app_bot_login
    )
    app_partial = bool(settings.github_app_id or settings.github_app_private_key_path) and not app_configured
    return (
        app_configured if scope.github_auth_mode == "app"
        else bool(settings.github_token) if scope.github_auth_mode == "ambient"
        else not app_partial and (bool(settings.github_token) or app_configured)
    )


def _scope_response(
    scope: TeamGithubScope, auto_merges_last_24h: int | None = None
) -> TeamGithubScopeResponse:
    from app.services.github_review_causes import effective_review_causes

    return TeamGithubScopeResponse(
        id=scope.id,
        preset_id=scope.preset_id,
        repo_owner=scope.repo_owner,
        repo_name=scope.repo_name,
        repo_path=scope.repo_path,
        dispatch_label=scope.dispatch_label,
        design_label=scope.design_label,
        merge_policy=scope.merge_policy,
        review_hold_label=scope.review_hold_label,
        delivery_policy=scope_policy(scope),
        test_suites=scope.test_suites or [],
        review_causes=effective_review_causes(scope),
        design_review=GithubDesignReviewSettings.model_validate(scope.design_review or {}),
        size_exclusion_globs=scope.size_exclusion_globs or [],
        other_ready_labels=scope.other_ready_labels or [],
        delivery_policy_revision=scope.delivery_policy_revision,
        github_auth_mode=scope.github_auth_mode,
        github_auth_configured=_scope_auth_configured(scope),
        github_poll_token_configured=bool(settings.github_token),
        github_rate_limit=github_rate_limit_service.polling_status(),
        max_approval_rounds=scope.max_approval_rounds,
        max_concurrent_dispatched=scope.max_concurrent_dispatched,
        max_verification_retries=scope.max_verification_retries,
        max_review_rounds=scope.max_review_rounds,
        max_auto_merges_per_day=scope.max_auto_merges_per_day,
        max_item_effort_minutes=scope.max_item_effort_minutes,
        merge_check_wait_minutes=scope.merge_check_wait_minutes,
        effort_extension_cap_minutes=scope.effort_extension_cap_minutes,
        effort_extension_cap_percent=scope.effort_extension_cap_percent,
        max_plan_estimate_minutes=effort_limit_service.plan_estimate_limit(scope),
        initial_paths_required=scope.initial_paths_required,
        auto_merges_last_24h=auto_merges_last_24h,
        base_ref=scope.base_ref,
        builds_out_of_tree=scope.builds_out_of_tree,
        build_dir_template=scope.build_dir_template,
        build_command_hint=scope.build_command_hint,
        max_build_parallelism=scope.max_build_parallelism,
        continuation_enabled=scope.continuation_enabled,
        max_continuation_revisions=scope.max_continuation_revisions,
        max_continuation_failed_heads=scope.max_continuation_failed_heads,
        max_failed_heads_per_revision=scope.max_failed_heads_per_revision,
        max_scope_paths=scope.max_scope_paths,
        max_scope_commands=scope.max_scope_commands,
        max_scope_amendments=scope.max_scope_amendments,
        max_scope_amendment_requests=scope.max_scope_amendment_requests,
        max_amendment_added_paths=scope.max_amendment_added_paths,
        max_companion_paths=scope.max_companion_paths,
        continuation_allowed_reasons=scope.continuation_allowed_reasons,
        verifier_roles=scope.verifier_roles,
        enabled=scope.enabled,
        last_polled_at=scope.last_polled_at,
        created_at=scope.created_at,
        updated_at=scope.updated_at,
    )


def _workspace_lease_state(workspace: GithubWorkspace) -> str:
    if workspace.leased_item_id is not None:
        return "leased"
    if not workspace.enabled:
        return "disabled"
    if not workspace.dispatchable:
        return "disabled_for_dispatch"
    return "available"


def _workspace_response(workspace: GithubWorkspace) -> GithubWorkspaceResponse:
    lease_age_seconds = None
    if workspace.leased_item_id is not None and workspace.leased_at is not None:
        lease_age_seconds = max(
            0, int((datetime.utcnow() - workspace.leased_at).total_seconds())
        )
    return GithubWorkspaceResponse(
        id=workspace.id,
        scope_id=workspace.scope_id,
        path=workspace.path,
        kind=workspace.kind,
        lease_state=_workspace_lease_state(workspace),
        dispatchable=workspace.dispatchable,
        leased_item_id=workspace.leased_item_id,
        leased_at=workspace.leased_at,
        released_at=workspace.released_at,
        lease_last_owner_contact_at=workspace.lease_last_owner_contact_at,
        lease_release_reminded_at=workspace.lease_release_reminded_at,
        lease_age_seconds=lease_age_seconds,
        provision_error=workspace.provision_error,
        enabled=workspace.enabled,
        created_at=workspace.created_at,
        updated_at=workspace.updated_at,
    )


def _approval_authority_response(
    approval: GithubApprovalRequest,
) -> GithubApprovalRequestResponse:
    return GithubApprovalRequestResponse(
        id=approval.id,
        work_item_id=approval.work_item_id,
        request_kind=approval.request_kind,
        dispatch_nonce=approval.dispatch_nonce,
        approval_round=approval.approval_round,
        owner_member_id=approval.owner_member_id,
        leader_member_id=approval.leader_member_id,
        request_message_id=approval.request_message_id,
        decision_message_id=approval.decision_message_id,
        scope_revision_id=approval.scope_revision_id,
        status=approval.status,
        reason=approval.reason,
        created_at=approval.created_at,
        decided_at=approval.decided_at,
        superseded_at=approval.superseded_at,
    )


def _scope_revision_response(
    revision: GithubAttemptScopeRevision,
    *,
    include_commands: bool = True,
    approval: GithubApprovalRequest | None = None,
    effort: dict | None = None,
    current_view: bool = False,
) -> GithubScopeRevisionResponse:
    """``current_view``: the owner's current context, where an ended revision's prohibitions are not shown (#1185)."""
    in_force = revision.status in ("active", "submitted")
    return GithubScopeRevisionResponse(
        id=revision.id,
        work_item_id=revision.work_item_id,
        dispatch_nonce=revision.dispatch_nonce,
        revision=revision.revision,
        owner_slot_id=revision.owner_slot_id,
        owner_member_id=revision.owner_member_id,
        origin_kind=revision.origin_kind,
        amendment_base_paths=revision.amendment_base_paths,
        amendment_added_paths=revision.amendment_added_paths,
        previous_scope_revision=revision.previous_scope_revision,
        phase=revision.phase,
        execution_target=revision.execution_target,
        summary=revision.summary,
        allowed_paths=revision.allowed_paths,
        allowed_actions=revision.allowed_actions,
        allowed_commands=revision.allowed_commands if include_commands else [],
        prohibited_actions=revision.prohibited_actions if in_force or not current_view else [],
        prohibitions_in_force=in_force,
        tool_fallbacks=revision.tool_fallbacks,
        baseline_head_sha=revision.baseline_head_sha,
        baseline_tree_sha=revision.baseline_tree_sha,
        originating_escalation_reason=revision.originating_escalation_reason,
        expected_workspace_id=revision.expected_workspace_id,
        max_failed_heads=revision.max_failed_heads,
        failed_head_count=revision.failed_head_count,
        last_failed_head_sha=revision.last_failed_head_sha,
        status=revision.status,
        recovery_checkpoint_stage=revision.recovery_checkpoint_stage,
        approval_request_id=revision.approval_request_id,
        delivery_message_id=revision.delivery_message_id,
        approved_at=revision.approved_at,
        delivered_at=revision.delivered_at,
        acknowledged_at=revision.acknowledged_at,
        last_delivery_attempt_at=revision.last_delivery_attempt_at,
        delivery_attempt_count=revision.delivery_attempt_count,
        last_ack_nudge_at=revision.last_ack_nudge_at,
        result_summary=revision.result_summary,
        evidence=revision.evidence,
        submitted_head_sha=revision.submitted_head_sha,
        submitted_at=revision.submitted_at,
        completed_at=revision.completed_at,
        cancelled_at=revision.cancelled_at,
        cancellation_reason=revision.cancellation_reason,
        expires_at=revision.expires_at,
        created_at=revision.created_at,
        approval_request=(
            _approval_authority_response(approval) if approval is not None else None
        ),
        effort=effort,
    )


def _retry_conflict(item: GithubWorkItem, block_code: str) -> HTTPException:
    if block_code == "not_escalated":
        message = "Only escalated work items can be retried"
    elif block_code == "active_continuation":
        message = (
            f"Work item has active continuation revision "
            f"{item.active_scope_revision}; continue or cancel that attempt first."
        )
    elif block_code == "approval_pending":
        message = "Work item has a pending approval request; resolve it before retrying."
    elif block_code == "pr_preserved":
        message = (
            f"Work item has PR #{item.pr_number} already open; retry would orphan it. "
            "Resolve or close the PR first."
        )
    else:
        message = "Work item cannot be retried safely"
    return _conflict(message, block_code)


async def _sync_github_jobs(db: AsyncSession) -> None:
    await github_dispatch_scheduler.sync_jobs(db)


async def _scope_identity_in_use(db: AsyncSession, scope_id: int, *, may_wait: bool = False) -> bool:
    """``may_wait``: an item that only waits does not count. One with a prepared start does."""
    leased_workspace = (
        await db.execute(
            select(GithubWorkspace.id)
            .where(
                GithubWorkspace.scope_id == scope_id,
                GithubWorkspace.leased_item_id.is_not(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if leased_workspace is not None:
        return True
    active_attempt = (
        await db.execute(
            select(GithubWorkItem.id)
            .where(
                GithubWorkItem.scope_id == scope_id,
                GithubWorkItem.dispatch_status.in_(
                    (
                        "pending",
                        "dispatched",
                        "verifying",
                        "ready_for_review",
                        "awaiting_human_review",
                        "escalated",
                        "failed",
                    )
                ),
                *((or_(GithubWorkItem.dispatch_status != "pending", GithubWorkItem.dispatch_nonce.is_not(None)),)
                  if may_wait else ()),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return active_attempt is not None


_SCOPE_CONFIGURATION_FIELDS = (
    *TeamGithubScopeSafetyBounds.model_fields,
    "merge_check_wait_minutes", "effort_extension_cap_minutes", "effort_extension_cap_percent",
    "preset_id", "repo_owner", "repo_name", "repo_path", "dispatch_label", "design_label", "design_review",
    "merge_policy", "review_hold_label", "test_suites", "review_causes", "size_exclusion_globs", "max_approval_rounds",
    "other_ready_labels",
    "max_concurrent_dispatched", "max_verification_retries", "max_review_rounds",
    "max_auto_merges_per_day", "max_item_effort_minutes", "max_plan_estimate_minutes", "initial_paths_required", "base_ref",
    "builds_out_of_tree", "build_dir_template",
    "build_command_hint", "max_build_parallelism", "github_auth_mode", "github_app_installation_id",
    "continuation_enabled", "max_continuation_revisions", "max_continuation_failed_heads",
    "max_failed_heads_per_revision", "max_scope_paths", "max_scope_commands", "enabled",
)


def _scope_configuration(scope: TeamGithubScope) -> tuple[object, ...]:
    return tuple(getattr(scope, field) for field in _SCOPE_CONFIGURATION_FIELDS)


async def _scope_residual_workspace_authority(db: AsyncSession, scope_id: int) -> bool:
    """Residual workspace lease authority for a scope.

    A released workspace with residual lease fields, or an unreleased lease,
    is residual authority that must block effective changes.
    """
    residual = (await db.execute(select(GithubWorkspace.id).where(
        GithubWorkspace.scope_id == scope_id,
        or_(GithubWorkspace.leased_item_id.is_not(None),
            GithubWorkspace.lease_token.is_not(None),
            GithubWorkspace.leased_owner_pid.is_not(None),
            GithubWorkspace.leased_owner_proc_start.is_not(None),
            GithubWorkspace.push_token_expires_at.is_not(None),
            and_(GithubWorkspace.leased_at.is_not(None),
                 GithubWorkspace.released_at.is_(None))),
    ).limit(1))).scalar_one_or_none()
    return residual is not None


async def _reserve_scope_writer(db: AsyncSession, scope_id: int, *, actor: dict | None = None) -> TeamGithubScope:
    """Acquire the SQLite writer before authoritative scope-use checks."""
    if db.get_bind().dialect.name != "sqlite":
        raise HTTPException(status_code=503, detail="scope_update_serialization_unavailable")
    try:
        result = await db.execute(
            update(TeamGithubScope)
            .where(TeamGithubScope.id == scope_id)
            .values(id=TeamGithubScope.id)
            .execution_options(synchronize_session=False)
        )
    except OperationalError as exc:
        await db.rollback()
        await _observe_policy_rejection(
            db, "scope_changed_during_update", scope_id=scope_id, actor=actor or _write_actor(None))
        raise HTTPException(status_code=409, detail="scope_changed_during_update") from exc
    if result.rowcount != 1:
        raise HTTPException(status_code=404, detail="GitHub scope not found")
    return (await db.execute(
        select(TeamGithubScope)
        .where(TeamGithubScope.id == scope_id)
        .execution_options(populate_existing=True)
    )).scalar_one()


async def _resolve_app_installation_for_repository(owner: str, repo: str) -> int:
    try:
        github_app_auth_service.require_configuration(require_bot_login=True)
        installation_id = await github_app_auth_service.resolve_installation(
            owner, repo
        )
    except GithubAppAuthError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": exc.code, "message": "GitHub App access could not be verified."},
        ) from exc
    if installation_id is None:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "app_installation_missing",
                "message": "The configured GitHub App is not installed for this repository.",
            },
        )
    return installation_id


async def _resolve_scope_app_installation(scope: TeamGithubScope) -> int:
    return await _resolve_app_installation_for_repository(scope.repo_owner, scope.repo_name)


def _apply_scope_create(
    scope: TeamGithubScope,
    request: TeamGithubScopeCreate | TeamGithubScopeUpdate,
    *,
    normalized_repo_path: str | None = None,
) -> None:
    if request.repo_owner is not None:
        scope.repo_owner = _clean_repo_part(request.repo_owner, "Repo owner")
    if request.repo_name is not None:
        scope.repo_name = _clean_repo_part(request.repo_name, "Repo name")
    if request.repo_path is not None:
        if normalized_repo_path is None:
            normalized_repo_path, _ = agent_team_service.normalize_repo_path(request.repo_path)
        scope.repo_path = normalized_repo_path
    if request.dispatch_label is not None:
        scope.dispatch_label = _clean_label(request.dispatch_label, "Dispatch label")
    if request.design_label is not None:
        scope.design_label = _clean_label(request.design_label, "Design label")
    if request.merge_policy is not None:
        scope.merge_policy = request.merge_policy
    if "test_suites" in request.model_fields_set:
        scope.test_suites = [suite.model_dump(mode="json") for suite in request.test_suites]
    if "review_causes" in request.model_fields_set:
        scope.review_causes = request.review_causes
    if "design_review" in request.model_fields_set:
        scope.design_review = request.design_review.model_dump(mode="json") if request.design_review else None
    if "size_exclusion_globs" in request.model_fields_set:
        scope.size_exclusion_globs = request.size_exclusion_globs
    if "other_ready_labels" in request.model_fields_set:
        scope.other_ready_labels = request.other_ready_labels
    if has_other_ready_label(scope, [scope.dispatch_label or ""]):  # also when only the own label changes
        raise HTTPException(status_code=422, detail="own_ready_label_is_not_of_another_factory")
    if "review_hold_label" in request.model_fields_set:
        scope.review_hold_label = (
            _clean_label(request.review_hold_label, "Review hold label")
            if request.review_hold_label is not None else None
        )
    if request.max_approval_rounds is not None:
        scope.max_approval_rounds = request.max_approval_rounds
    if request.max_concurrent_dispatched is not None:
        scope.max_concurrent_dispatched = request.max_concurrent_dispatched
    if request.max_verification_retries is not None:
        scope.max_verification_retries = request.max_verification_retries
    if isinstance(request, TeamGithubScopeCreate) or "max_review_rounds" in request.model_fields_set:
        scope.max_review_rounds = request.max_review_rounds
    if request.max_auto_merges_per_day is not None:
        scope.max_auto_merges_per_day = request.max_auto_merges_per_day
    if request.max_item_effort_minutes is not None:
        scope.max_item_effort_minutes = request.max_item_effort_minutes
    if request.merge_check_wait_minutes is not None:
        scope.merge_check_wait_minutes = request.merge_check_wait_minutes
    if request.effort_extension_cap_minutes is not None:
        scope.effort_extension_cap_minutes = request.effort_extension_cap_minutes
    if request.effort_extension_cap_percent is not None:
        scope.effort_extension_cap_percent = request.effort_extension_cap_percent
    if "max_plan_estimate_minutes" in request.model_fields_set:
        scope.max_plan_estimate_minutes = request.max_plan_estimate_minutes
    if request.initial_paths_required is not None:
        scope.initial_paths_required = request.initial_paths_required
    if (scope.max_plan_estimate_minutes is not None
            and scope.max_plan_estimate_minutes > scope.max_item_effort_minutes):
        raise HTTPException(status_code=422, detail="plan_estimate_limit_exceeds_effort_ceiling")
    if request.base_ref is not None:
        scope.base_ref = _clean_required(request.base_ref, "Base ref")
    if request.github_auth_mode is not None:
        scope.github_auth_mode = request.github_auth_mode
    if request.builds_out_of_tree is not None:
        scope.builds_out_of_tree = request.builds_out_of_tree
    if request.build_dir_template is not None:
        scope.build_dir_template = _validate_template(
            request.build_dir_template,
            label="Build directory template",
            allowed_fields={"issue_number"},
            render_values={"issue_number": 1},
        )
    if "build_command_hint" in request.model_fields_set:
        scope.build_command_hint = (
            _validate_template(
                request.build_command_hint,
                label="Build command hint",
                allowed_fields={"build_dir", "parallelism"},
                render_values={"build_dir": "build", "parallelism": 4},
            )
            if request.build_command_hint and request.build_command_hint.strip()
            else None
        )
    if request.max_build_parallelism is not None:
        scope.max_build_parallelism = request.max_build_parallelism
    if request.enabled is not None:
        scope.enabled = request.enabled
    scope.updated_at = datetime.utcnow()


class _StatusRule(NamedTuple):
    """Who may report a status and whether its lease token is required."""

    role: str
    refusal: str
    lease_token_required: bool = False


_OWNER = _StatusRule("owner", "not_item_owner")

_DISPATCH_STATUS_RULES: dict[str, _StatusRule] = {
    "triaging": _OWNER,
    "in_progress": _OWNER,
    "blocked": _OWNER,
    "ack_received": _OWNER,
    "handoff_initiated": _OWNER,
    "revision_requested": _OWNER,
    "handoff_accepted": _StatusRule("target", "not_handoff_target"),
    "handoff_withdrawn": _StatusRule("leader", "current_leader_required"),
    "pr_opened": _StatusRule("owner", "not_item_owner", lease_token_required=True),
    "pr_ready": _StatusRule("owner", "not_item_owner", lease_token_required=True),
    "continuation_completed": _StatusRule(
        "owner",
        "not_item_owner",
        lease_token_required=True,
    ),
    "diagnostic_completed": _StatusRule(
        "owner",
        "not_item_owner",
        lease_token_required=True,
    ),
    "workspace_released": _StatusRule(
        "owner",
        "not_item_owner",
        lease_token_required=True,
    ),
}


async def _authorize_dispatch_report(
    db: AsyncSession,
    item: GithubWorkItem,
    report: DispatchStatusReport,
    session: MailAgentSession | None,
) -> None:
    """Authorize a dispatch report before any status branch mutates state."""
    if session is None:
        raise HTTPException(status_code=401, detail="session_token_required")

    slot_id = require_session_slot(session)
    if report.reporting_slot_id is not None and report.reporting_slot_id != slot_id:
        raise HTTPException(status_code=403, detail="slot_claim_mismatch")
    report.reporting_slot_id = slot_id

    rule = _DISPATCH_STATUS_RULES.get(report.status)
    if rule is None:
        raise HTTPException(status_code=400, detail=f"unknown status {report.status}")

    if rule.role == "leader":
        return  # The withdrawal checks the authenticated Leader under the team dispatch lock.

    authorized = item.owner_slot_id if rule.role == "owner" else item.handoff_target_slot_id
    if authorized is None or slot_id != authorized:
        raise HTTPException(status_code=403, detail=rule.refusal)

    if rule.lease_token_required:
        if report.lease_token is None:
            raise HTTPException(status_code=400, detail="lease_token required")
        if report.status == "workspace_released":
            return
        workspace = await github_workspace_service.get_leased_workspace(db, item.id)
        if workspace is None or workspace.lease_token != report.lease_token:
            raise HTTPException(
                status_code=409,
                detail=f"lease_token does not match the current lease for item {item.id}",
            )


async def _observe_terminal_dispatch_report(db, item, report, session):
    """Keep an authorized status note without changing terminal item facts."""
    from app.services import factory_audit_service as _audit

    observed = await _audit.record_observation(
        db,
        event_kind="owner_status_report",
        source="agent_teams.report_dispatch_status",
        occurred_at=datetime.now(timezone.utc),
        actor=_session_actor(session),
        scope_id=item.scope_id,
        item_id=item.id,
        action_outcome="rejected",
        sanitized_reason="terminal_status_report_ignored",
        after_values={"status": report.status, "dispatch_status": item.dispatch_status,
                      "status_note": report.note},
    )
    if observed is None:
        raise HTTPException(status_code=503, detail="terminal_status_report_audit_unavailable")


@router.post("/git-credential", response_model=GithubCredentialResponse)
async def get_github_credential(
    credential: GithubCredentialRequest,
    http_request: Request,
    http_response: Response,
    db: AsyncSession = Depends(get_db),
):
    """Mint a repository-scoped credential for the kernel-derived owner."""
    if not _is_loopback_request(http_request):
        raise HTTPException(status_code=403, detail="loopback_required")
    if credential.path is None or not credential.path.strip():
        raise HTTPException(status_code=400, detail="credential_path_required")
    if credential.protocol != "https" or credential.host != "github.com":
        raise HTTPException(status_code=403, detail="credential_target_refused")

    leased = (
        await db.execute(
            select(GithubWorkspace, GithubWorkItem, TeamGithubScope)
            .join(GithubWorkItem, GithubWorkspace.leased_item_id == GithubWorkItem.id)
            .join(TeamGithubScope, GithubWorkspace.scope_id == TeamGithubScope.id)
            .where(GithubWorkspace.lease_token == credential.workspace_token)
        )
    ).one_or_none()
    if leased is None:
        raise HTTPException(status_code=403, detail="workspace_lease_not_current")
    workspace, item, scope = leased
    requested_repo = _normalized_credential_repo(credential.path)
    expected_repo = f"{scope.repo_owner}/{scope.repo_name}"
    if requested_repo != expected_repo:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "credential_repo_mismatch",
                "message": (
                    f"Credential requested for {requested_repo}; lease covers "
                    f"{expected_repo}"
                ),
            },
        )
    if scope.github_auth_mode != "app" or scope.github_app_installation_id is None:
        raise HTTPException(status_code=501, detail="app_auth_not_available")
    try:
        github_app_auth_service.require_configuration(require_bot_login=True)
    except GithubAppAuthError as exc:
        raise HTTPException(status_code=503, detail="app_auth_unconfigured") from exc

    resolution = resolve_request_pane_detailed(http_request, max_parent_walk=16)
    if resolution.pane is None:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "pane_unresolved",
                "stop_reason": resolution.stop_reason,
                "max_parent_walk": resolution.max_parent_walk,
                "walked_pids": list(resolution.walked_pids),
            },
        )
    pane = resolution.pane

    async with github_workspace_service.config_lock(workspace.id):
        current = (
            await db.execute(
                select(GithubWorkspace, GithubWorkItem, TeamGithubScope)
                .join(
                    GithubWorkItem,
                    GithubWorkspace.leased_item_id == GithubWorkItem.id,
                )
                .join(TeamGithubScope, GithubWorkspace.scope_id == TeamGithubScope.id)
                .where(
                    GithubWorkspace.id == workspace.id,
                    GithubWorkspace.lease_token == credential.workspace_token,
                )
            )
        ).one_or_none()
        if current is None:
            raise HTTPException(status_code=403, detail="workspace_lease_not_current")
        current_workspace, current_item, current_scope = current
        if (
            current_scope.github_auth_mode != "app"
            or current_scope.github_app_installation_id is None
        ):
            raise HTTPException(status_code=501, detail="app_auth_not_available")
        binding = (
            await db.execute(
                select(AgentPaneBinding).where(
                    AgentPaneBinding.pane_pid == pane.pane_pid,
                    AgentPaneBinding.pane_proc_start == pane.pane_proc_start,
                )
            )
        ).scalar_one_or_none()
        if binding is None or binding.slot_id != current_item.owner_slot_id:
            raise HTTPException(status_code=403, detail="not_item_owner")
        cache_subject = github_workspace_service.push_token_subject(
            current_workspace.id,
            credential.workspace_token,
            binding.slot_id,
        )
        previous_quarantine = current_workspace.push_token_expires_at

        async def restore_preexisting_quarantine() -> None:
            cached_expiry = github_app_auth_service.cached_repository_token_expiry(
                int(current_scope.github_app_installation_id),
                current_scope.repo_owner,
                current_scope.repo_name,
                purpose="push",
                cache_subject=cache_subject,
            )
            cached_quarantine = (
                cached_expiry.astimezone(timezone.utc).replace(tzinfo=None)
                + timedelta(minutes=1)
                if cached_expiry is not None
                else None
            )
            current_workspace.push_token_expires_at = max(
                (
                    expiry
                    for expiry in (previous_quarantine, cached_quarantine)
                    if expiry is not None
                ),
                default=None,
            )
            current_workspace.updated_at = datetime.utcnow()
            await db.commit()

        current_workspace.push_token_expires_at = datetime.utcnow() + timedelta(
            minutes=65
        )
        current_workspace.updated_at = datetime.utcnow()
        await db.commit()
        try:
            password = await github_app_auth_service.mint_repository_token(
                int(current_scope.github_app_installation_id),
                current_scope.repo_owner,
                current_scope.repo_name,
                purpose="push",
                cache_subject=cache_subject,
            )
        except GithubAppNotInstalled as exc:
            await restore_preexisting_quarantine()
            raise HTTPException(status_code=409, detail=exc.code) from exc
        except GithubAppUnconfigured as exc:
            await restore_preexisting_quarantine()
            raise HTTPException(status_code=503, detail=exc.code) from exc
        except GithubAppMintRejected as exc:
            await restore_preexisting_quarantine()
            raise HTTPException(status_code=502, detail=exc.code) from exc
        except GithubAppAuthError as exc:
            raise HTTPException(status_code=502, detail=exc.code) from exc

        after = (
            await db.execute(
                select(
                    GithubWorkspace.lease_token,
                    GithubWorkspace.leased_item_id,
                    GithubWorkItem.owner_slot_id,
                )
                .join(
                    GithubWorkItem,
                    GithubWorkspace.leased_item_id == GithubWorkItem.id,
                )
                .where(GithubWorkspace.id == current_workspace.id)
            )
        ).one_or_none()
        if (
            after is None
            or after.lease_token != credential.workspace_token
            or after.leased_item_id != current_item.id
        ):
            raise HTTPException(status_code=409, detail="workspace_lease_changed")
        if after.owner_slot_id != binding.slot_id:
            raise HTTPException(status_code=403, detail="not_item_owner")
        token_expiry = github_app_auth_service.cached_repository_token_expiry(
            int(current_scope.github_app_installation_id),
            current_scope.repo_owner,
            current_scope.repo_name,
            purpose="push",
            cache_subject=cache_subject,
        )
        if token_expiry is None:
            raise HTTPException(status_code=502, detail="app_token_expiry_missing")
        current_workspace.push_token_expires_at = (
            token_expiry.astimezone(timezone.utc).replace(tzinfo=None)
            + timedelta(minutes=1)
        )
        current_workspace.updated_at = datetime.utcnow()
        await db.commit()
    http_response.headers["Cache-Control"] = "no-store"
    return GithubCredentialResponse(username="x-access-token", password=password)


@router.post("/dispatch-status")
async def report_dispatch_status(
    report: DispatchStatusReport,
    session: MailAgentSession | None = Depends(mail_session),
    db: AsyncSession = Depends(get_db),
):
    item = await db.get(GithubWorkItem, report.work_item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="work item not found")
    if report.status == "revision_requested":
        raise HTTPException(status_code=409, detail="use_synth_city_approve_work_item")
    scope = await db.get(TeamGithubScope, item.scope_id)
    await _authorize_dispatch_report(db, item, report, session)

    if report.status == "in_progress" and report.lease_token is not None:
        workspace = await github_workspace_service.get_leased_workspace(db, item.id)
        if workspace is None or workspace.lease_token is None or not hmac.compare_digest(
            workspace.lease_token.encode("utf-8"), report.lease_token.encode("utf-8"),
        ):
            await _observe_refusal(
                db,
                event_kind="owner_status_report",
                source="agent_teams.report_dispatch_status.in_progress",
                actor=_session_actor(session),
                code="lease_token_mismatch",
                scope_id=item.scope_id,
                item_id=item.id,
            )
            raise HTTPException(status_code=403, detail="lease_token_mismatch")

    if report.status == "handoff_withdrawn":
        from app.services.github_coordination_service import CoordinationError

        try:
            await github_dispatch_service.withdraw_queued_handoff(
                db, item, scope, leader_session=session, dispatch_nonce=report.dispatch_nonce,
            )
        except CoordinationError as exc:
            await db.rollback()
            raise HTTPException(status_code=exc.status, detail=exc.code) from exc
    elif item.dispatch_status in TERMINAL_ITEMS and report.status != "workspace_released":
        await _observe_terminal_dispatch_report(db, item, report, session)
    elif report.status == "triaging":
        if report.note is not None:
            item.status_note = report.note
            item.updated_at = datetime.utcnow()
            await db.commit()
    elif report.status == "handoff_initiated":
        if report.reassign_to_slot_id is None:
            raise HTTPException(status_code=400, detail="reassign_to_slot_id required")
        if session is None:
            raise HTTPException(status_code=401, detail="session_token_required")
        # The route's actual item and scope identity is captured before any
        # await; a refusal may roll back and expire the loaded rows.
        handoff_item_id = item.id
        handoff_scope_id = item.scope_id
        try:
            await github_dispatch_service.initiate_handoff(
                db,
                item,
                scope,
                initiating_slot_id=require_session_slot(session),
                target_slot_id=report.reassign_to_slot_id,
                actor=_session_actor(session),
            )
        except ResumeAttemptError as exc:
            await _observe_handoff_rejection(
                db,
                session,
                item_id=handoff_item_id,
                scope_id=handoff_scope_id,
                code=exc.block_code,
            )
            status_code = 403 if exc.block_code == "not_item_owner" else 409
            raise HTTPException(status_code=status_code, detail=exc.block_code) from exc
    elif report.status == "handoff_accepted":
        if session is None:
            raise HTTPException(status_code=401, detail="session_token_required")
        accepting_slot_id = require_session_slot(session)
        if session.bound_pane_pid is None or session.bound_pane_proc_start is None:
            raise HTTPException(status_code=403, detail="bind_unverifiable")
        acceptance_item_id = item.id
        acceptance_scope_id = item.scope_id
        # The actor is captured before the service call: a refusal rolls
        # back and expires the loaded session row.
        acceptance_actor = _session_actor(session)
        try:
            await github_dispatch_service.accept_handoff(
                db,
                item,
                accepting_slot_id,
                accepting_pane_pid=session.bound_pane_pid,
                accepting_pane_proc_start=session.bound_pane_proc_start,
                actor=acceptance_actor,
            )
        except GithubWorkspaceCredentialRevokeError as exc:
            # C09: the old owner's push access revocation is unproved; the
            # acceptance rolled back.
            from app.services import factory_audit_service as _audit
            await _audit.record_observation(
                db,
                event_kind="handoff_acceptance",
                source="agent_teams.report_dispatch_status.handoff_accepted",
                occurred_at=datetime.now(timezone.utc),
                actor=acceptance_actor,
                scope_id=acceptance_scope_id,
                item_id=acceptance_item_id,
                action_outcome="uncertain",
                sanitized_reason="push access revocation unproved; acceptance rolled back",
                correlation_id=f"handoff_acceptance:uncertain:{acceptance_item_id}",
            )
            raise HTTPException(status_code=503, detail=exc.block_code) from exc
        except HandoffExternalEffectError as exc:
            # R07: the acceptance rolled back after an external stage began.
            # The known effects are kept; an unproved identity state is
            # uncertain, never an ordinary rejection.
            from app.services import factory_audit_service as _audit
            effects = "; ".join(f"{name} {state}" for name, state in sorted(exc.effects.items()))
            await _audit.record_observation(
                db,
                event_kind="handoff_acceptance",
                source="agent_teams.report_dispatch_status.handoff_accepted",
                occurred_at=datetime.now(timezone.utc),
                actor=acceptance_actor,
                scope_id=acceptance_scope_id,
                item_id=acceptance_item_id,
                action_outcome="uncertain" if exc.uncertain else "rejected",
                sanitized_reason=f"acceptance rolled back after external effects: {effects}",
                correlation_id=f"handoff_acceptance:external:{acceptance_item_id}",
            )
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            await _observe_refusal(
                db,
                event_kind="handoff_acceptance",
                source="agent_teams.report_dispatch_status.handoff_accepted",
                actor=acceptance_actor,
                code=_handoff_acceptance_code(str(exc)),
                scope_id=acceptance_scope_id,
                item_id=acceptance_item_id,
            )
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    elif report.status == "blocked":
        scope_id, owner_slot_id = item.scope_id, item.owner_slot_id
        applied = await github_dispatch_service._escalate_current_item(
            db, item, _item_identity(item), "plan_blocked", report.note)
        if not applied:
            # A merge can win after authorization. The guarded escalation
            # refreshes the item and cannot overwrite the newer state.
            if (item.dispatch_status in TERMINAL_ITEMS and item.scope_id == scope_id
                    and item.owner_slot_id == owner_slot_id):
                await _observe_terminal_dispatch_report(db, item, report, session)
            else:
                raise HTTPException(status_code=409, detail="dispatch_report_context_changed")
    elif report.status == "ack_received":
        evidence = await github_dispatch_service.record_ack_received(db, item, scope)
        if not evidence.ok:
            raise HTTPException(status_code=409, detail=evidence.reason)
    elif report.status == "pr_opened":
        if report.pr_number is None:
            raise HTTPException(status_code=400, detail="pr_number required")
        if report.head_ref is not None:
            raise HTTPException(status_code=400, detail="head_ref is not valid for pr_opened")
        try:
            await github_verification_service.report_pr_opened(
                db, item, scope, report.pr_number, github_client
            )
        except httpx.TimeoutException as exc:
            raise HTTPException(
                status_code=503,
                detail="github_upstream_timeout",
            ) from exc
        except (httpx.HTTPError, GithubClientResponseError) as exc:
            raise HTTPException(
                status_code=502,
                detail="github_upstream_error",
            ) from exc
        except TerminalRevisionContextChanged as exc:
            raise HTTPException(status_code=409, detail="dispatch_report_context_changed") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    elif report.status == "pr_ready":
        if report.pr_number is not None:
            raise HTTPException(status_code=400, detail="pr_number is not valid for pr_ready")
        if report.head_ref is None or not report.head_ref.strip():
            raise HTTPException(status_code=400, detail="head_ref required")
        try:
            await github_verification_service.report_pr_ready(
                db,
                item,
                scope,
                report.head_ref,
                report.lease_token or "",
                github_client,
            )
        except GithubAppNotInstalled as exc:
            raise HTTPException(status_code=409, detail=exc.code) from exc
        except GithubAppUnconfigured as exc:
            raise HTTPException(status_code=503, detail=exc.code) from exc
        except GithubAppAuthError as exc:
            raise HTTPException(status_code=502, detail=exc.code) from exc
        except httpx.TimeoutException as exc:
            raise HTTPException(
                status_code=503,
                detail="github_upstream_timeout",
            ) from exc
        except (httpx.HTTPError, GithubClientResponseError) as exc:
            raise HTTPException(
                status_code=502,
                detail="github_upstream_error",
            ) from exc
        except TerminalRevisionContextChanged as exc:
            raise HTTPException(status_code=409, detail="dispatch_report_context_changed") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    elif report.status == "continuation_completed":
        if report.revision is None:
            raise HTTPException(status_code=400, detail="revision_required")
        if not report.dispatch_nonce:
            raise HTTPException(status_code=400, detail="dispatch_nonce_required")
        if not report.current_head_sha:
            raise HTTPException(status_code=400, detail="current_head_sha_required")
        if not report.summary or not report.summary.strip():
            raise HTTPException(status_code=400, detail="summary_required")
        if report.lease_token is None:
            raise HTTPException(status_code=400, detail="lease_token_required")
        try:
            await github_verification_service.submit_continuation_completion(
                db,
                item,
                scope,
                authenticated_owner_member_id=session.member_id,
                authenticated_owner_slot_id=int(report.reporting_slot_id),
                revision_number=report.revision,
                dispatch_nonce=report.dispatch_nonce,
                current_head_sha=report.current_head_sha,
                result_summary=report.summary.strip(),
                evidence=report.evidence or {},
                lease_token=report.lease_token,
            )
        except ContinuationCompletionError as exc:
            raise HTTPException(status_code=409, detail=exc.code) from exc
        except GithubAppAuthError as exc:
            raise HTTPException(status_code=409, detail=exc.code) from exc
        except GithubClientResponseError as exc:
            raise HTTPException(status_code=409, detail="github_snapshot_invalid") from exc
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail="github_snapshot_failed") from exc
    elif report.status == "diagnostic_completed":
        if report.revision is None:
            raise HTTPException(status_code=400, detail="revision_required")
        if not report.dispatch_nonce:
            raise HTTPException(status_code=400, detail="dispatch_nonce_required")
        if not report.current_head_sha:
            raise HTTPException(status_code=400, detail="current_head_sha_required")
        if not report.summary or not report.summary.strip():
            raise HTTPException(status_code=400, detail="summary_required")
        if not report.evidence:
            raise HTTPException(status_code=400, detail="evidence_required")
        if report.lease_token is None:
            raise HTTPException(status_code=400, detail="lease_token_required")
        try:
            await github_verification_service.submit_diagnostic_completion(
                db,
                item,
                scope,
                authenticated_owner_member_id=session.member_id,
                authenticated_owner_slot_id=int(report.reporting_slot_id),
                revision_number=report.revision,
                dispatch_nonce=report.dispatch_nonce,
                current_head_sha=report.current_head_sha,
                result_summary=report.summary.strip(),
                evidence=report.evidence,
                lease_token=report.lease_token,
            )
        except ContinuationCompletionError as exc:
            raise HTTPException(status_code=409, detail=exc.code) from exc
        except GithubAppAuthError as exc:
            raise HTTPException(status_code=409, detail=exc.code) from exc
        except GithubClientResponseError as exc:
            raise HTTPException(status_code=409, detail="github_snapshot_invalid") from exc
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail="github_snapshot_failed") from exc
    elif report.status == "in_progress":
        now = datetime.utcnow()
        item.last_nudge_at = None
        item.updated_at = now
        await db.commit()
    elif report.status == "workspace_released":
        item_id = item.id
        release_scope_id = item.scope_id
        owner_slot_id = item.owner_slot_id

        async def refuse_release(status_code: int, code: str, detail: str):
            # C09: an authenticated owner-release remedy refusal is recorded
            # for the actual item before the guard refuses. Guards are kept.
            await _observe_refusal(
                db,
                event_kind="workspace_release",
                source="agent_teams.report_dispatch_status.workspace_released",
                actor=_session_actor(session),
                code=code,
                scope_id=release_scope_id,
                item_id=item_id,
            )
            raise HTTPException(status_code=status_code, detail=detail)

        if report.reporting_slot_id != owner_slot_id:
            await refuse_release(
                403, "not_owner_slot", "only the owner slot may release its workspace")
        if report.lease_token is None:
            await refuse_release(400, "lease_token_required", "lease_token required")
        if item.escalation_reason == "review_rounds_exhausted":
            await refuse_release(409, "review_rounds_exhausted", "The review stop retains the workspace until a decision.")
        if item.dispatch_status not in _RELEASABLE_STATUSES:
            await refuse_release(
                409,
                "status_not_releasable",
                (
                    f"workspace cannot be released while the item is "
                    f"{item.dispatch_status}; release is legal only from "
                    f"{', '.join(_RELEASABLE_STATUSES)}"
                ),
            )
        workspace = await github_workspace_service.get_leased_workspace(db, item_id)
        if workspace is None:
            current_owner = (
                await db.execute(
                    select(GithubWorkItem.owner_slot_id).where(
                        GithubWorkItem.id == item_id
                    )
                )
            ).scalar_one()
            if current_owner != report.reporting_slot_id:
                await refuse_release(403, "not_item_owner", "not_item_owner")
        else:
            blocker = await github_workspace_service.release_blocker(scope, workspace, item)
            if blocker is not None:
                await refuse_release(
                    409,
                    "release_blocked",
                    (
                        f"workspace will not be released: {blocker}. Commit and "
                        "push, or report the situation in status_note and leave "
                        "the lease held."
                    ),
                )
            try:
                # C08: _authorize_dispatch_report proved this session. Its
                # member and session IDs are the trusted actor references.
                released = await github_workspace_service.release_by_owner(
                    db,
                    item_id,
                    actor_kind="member",
                    actor_member_id=session.member_id,
                    actor_session_id=session.id,
                    lease_token=report.lease_token,
                    workspace_id=workspace.id,
                    scope_id=scope.id,
                    owner_slot_id=int(report.reporting_slot_id),
                    expected_leased_at=workspace.leased_at,
                )
            except GithubWorkspaceCredentialRevokeError as exc:
                raise HTTPException(status_code=503, detail=exc.block_code) from exc
            if not released:
                current_owner = (
                    await db.execute(
                        select(GithubWorkItem.owner_slot_id).where(
                            GithubWorkItem.id == item_id
                        )
                    )
                ).scalar_one()
                current_lease = (
                    await db.execute(
                        select(GithubWorkspace.id).where(
                            GithubWorkspace.leased_item_id == item_id
                        )
                    )
                ).scalar_one_or_none()
                if current_lease is None and current_owner == report.reporting_slot_id:
                    pass
                else:
                    raise _conflict(
                        "The workspace lease or owner changed before release",
                        "lease_changed",
                    )
    else:
        raise HTTPException(status_code=400, detail=f"unknown status {report.status}")

    if (
        report.status != "workspace_released"
        and report.reporting_slot_id == item.owner_slot_id
    ):
        await github_workspace_service.touch_owner_contact(
            db,
            item.id,
            lease_token=report.lease_token,
            owner_slot_id=int(report.reporting_slot_id),
        )

    await db.refresh(item)
    return {
        "work_item_id": item.id,
        "dispatch_status": item.dispatch_status,
        "escalation_reason": item.escalation_reason,
        "handoff_state": item.handoff_state,
        "pr_number": item.pr_number,
    }


_CONTINUATION_REQUEST_ROUTE = "POST /github-work-items/{item_id}/continuation-requests"


@router.post(
    "/github-work-items/{item_id}/continuation-requests",
    response_model=GithubContinuationRequestResponse,
)
async def request_github_work_item_continuation(
    item_id: int,
    request: GithubContinuationProposalCreate,
    session: MailAgentSession | None = Depends(mail_session),
    db: AsyncSession = Depends(get_db),
):
    if session is None:
        raise HTTPException(status_code=401, detail="session_token_required")
    slot_id = require_session_slot(session)
    item = await db.get(GithubWorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="work_item_not_found")
    scope = await db.get(TeamGithubScope, item.scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="scope_not_found")
    request_scope_id = item.scope_id
    # Captured before the service call: a refusal may roll back and expire
    # the loaded session row.
    request_actor = _session_actor(session)
    # R07: once the request commits, a later failure concerns only its notice.
    committed_request: tuple[int, int] | None = None
    try:
        # Two explicit calls (no ** splat), so the state-namespace guard can see every field written (#1154).
        if isinstance(request, GithubScopeAmendmentCreate):
            revision, approval, _created = await github_approval_service.create_scope_amendment_request(
                db,
                item,
                scope,
                authenticated_owner_member_id=session.member_id,
                authenticated_owner_slot_id=slot_id,
                dispatch_nonce=request.dispatch_nonce,
                phase=request.phase,
                execution_target=request.execution_target,
                summary=request.summary,
                allowed_paths=request.allowed_paths,
                allowed_actions=request.allowed_actions,
                allowed_commands=request.allowed_commands,
                prohibited_actions=request.prohibited_actions,
                max_failed_heads=request.max_failed_heads,
                tool_fallbacks={
                    name: fallback.model_dump()
                    for name, fallback in request.tool_fallbacks.items()
                },
                lease_token=request.lease_token,
                actor=request_actor,
                withdrawn_paths=request.withdrawn_paths,
            )
        else:
            revision, approval, _created = await github_approval_service.create_continuation_request(
                db,
                item,
                scope,
                authenticated_owner_member_id=session.member_id,
                authenticated_owner_slot_id=slot_id,
                dispatch_nonce=request.dispatch_nonce,
                phase=request.phase,
                execution_target=request.execution_target,
                summary=request.summary,
                allowed_paths=request.allowed_paths,
                allowed_actions=request.allowed_actions,
                allowed_commands=request.allowed_commands,
                prohibited_actions=request.prohibited_actions,
                max_failed_heads=request.max_failed_heads,
                tool_fallbacks={
                    name: fallback.model_dump()
                    for name, fallback in request.tool_fallbacks.items()
                },
                lease_token=request.lease_token,
                actor=request_actor,
            )
        committed_request = (approval.id, revision.id)
        if isinstance(request, GithubScopeAmendmentCreate) and not _created and approval.status != "pending":
            return GithubContinuationRequestResponse(
                approval=_approval_authority_response(approval), revision=_scope_revision_response(revision))
        async with github_approval_service.continuation_transport_lock(approval.id):
            if await github_approval_service.expire_continuation_if_needed(
                db,
                approval,
                revision,
            ):
                raise GithubApprovalError("continuation_request_expired")
            async def renew_context_before_a_retry():
                # Anything may change while an attempt waits out a lock: read the rows again and repeat the same
                # expiry and pending checks as above, so the notice's own attempt, participant and status
                # checks run against current rows. A refusal here stops the retry before any notice.
                await db.refresh(item)
                await db.refresh(approval)
                await db.refresh(revision)
                if await github_approval_service.expire_continuation_if_needed(db, approval, revision):
                    raise GithubApprovalError("continuation_request_expired")
                if approval.status != "pending":
                    raise GithubApprovalError("request_not_pending")

            # The notice is an "ensure": it sends with a fixed delivery key and links with a guarded update, so
            # repeating it after a lock changes nothing twice. The nudge below is not repeated.
            _root, linked = await retry_when_busy(
                db,
                lambda: github_approval_service.ensure_continuation_request_message(
                    db,
                    item,
                    approval,
                    revision,
                ),
                route=_CONTINUATION_REQUEST_ROUTE,
                prepare=renew_context_before_a_retry,
            )
            if approval.status != "pending":
                raise GithubApprovalError("request_not_pending")
            if linked:
                # C09: the request notice is settled; its fact is separate
                # from the request fact.
                await _record_notice(
                    db,
                    event_kind="continuation_request_notification",
                    source="agent_teams.request_github_work_item_continuation",
                    actor=request_actor,
                    scope_id=request_scope_id,
                    item_id=item_id,
                    request_id=approval.id,
                    revision_id=revision.id,
                    outcome="applied",
                    reason="continuation request notice delivered",
                )
                try:
                    await github_approval_service.nudge_pending_continuation_leader(
                        db,
                        approval,
                        revision,
                        cooldown=timedelta(
                            seconds=(
                                settings.github_continuation_leader_nudge_cooldown_seconds
                            )
                        ),
                    )
                except OperationalError as exc:
                    if not is_sqlite_busy(exc):
                        raise
                    # The request and its notice are saved; the nudge is advisory and the recovery path nudges
                    # a pending request again. It is not repeated here.
                    logger.warning("sqlite_busy route=%s nudge skipped after the notice was saved",
                                   _CONTINUATION_REQUEST_ROUTE)
                    await db.rollback()
                    await db.refresh(approval)
                    await db.refresh(revision)
        return GithubContinuationRequestResponse(
            approval=_approval_authority_response(approval),
            revision=_scope_revision_response(revision),
        )
    except GithubApprovalError as exc:
        if committed_request is not None:
            # R07: the request stands; its notice is known not settled.
            await _observe_committed_request_notice(
                db, committed_request, actor=request_actor, scope_id=request_scope_id,
                item_id=item_id, outcome="rejected", reason=exc.detail)
        elif exc.status_code != 404:
            # C09: an authenticated owner request refusal is recorded.
            await _observe_refusal(
                db,
                event_kind="continuation_request",
                source="agent_teams.request_github_work_item_continuation",
                actor=request_actor,
                code=exc.detail,
                scope_id=request_scope_id,
                item_id=item_id,
            )
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except GithubAppAuthError as exc:
        raise HTTPException(status_code=409, detail=exc.code) from exc
    except GithubClientResponseError as exc:
        raise HTTPException(status_code=409, detail="github_snapshot_invalid") from exc
    except (MailAuthorityError, MailDeliveryIntegrityError) as exc:
        if committed_request is not None:
            await _observe_committed_request_notice(
                db, committed_request, actor=request_actor, scope_id=request_scope_id,
                item_id=item_id, outcome="uncertain",
                reason="continuation request notice unsettled after commit")
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="github_snapshot_failed") from exc
    except SqliteBusyExhausted as exc:
        # The request is saved and only its notice is unsettled: say so, and let the same request be repeated.
        if committed_request is not None:
            try:
                await _observe_committed_request_notice(
                    db, committed_request, actor=request_actor, scope_id=request_scope_id,
                    item_id=item_id, outcome="uncertain",
                    reason="continuation request notice unsettled after commit")
            except OperationalError as observe_exc:
                if not is_sqlite_busy(observe_exc):
                    raise
                logger.warning("sqlite_busy route=%s the unsettled-notice fact could not be written",
                               _CONTINUATION_REQUEST_ROUTE)
        raise HTTPException(status_code=503, detail="database_busy_request_saved",
                            headers={"Retry-After": "2"}) from exc
    except Exception:
        if committed_request is not None:
            # R07: a transport failure after the request commit is uncertain;
            # the committed request is never replayed.
            await _observe_committed_request_notice(
                db, committed_request, actor=request_actor, scope_id=request_scope_id,
                item_id=item_id, outcome="uncertain",
                reason="continuation request notice unsettled after commit")
        raise


async def _observe_committed_request_notice(
    db, committed_request: tuple[int, int], *, actor: dict, scope_id: int | None,
    item_id: int, outcome: str, reason: str,
) -> None:
    """R07: the notice result of a committed continuation request."""
    from app.services import factory_audit_service as _audit
    request_id, revision_id = committed_request
    operation_id = f"continuation_request_notification:request:{request_id}:{outcome}"
    await _audit.record_observation(
        db,
        event_kind="continuation_request_notification",
        source="agent_teams.request_github_work_item_continuation",
        occurred_at=datetime.now(timezone.utc),
        actor=actor,
        scope_id=scope_id,
        item_id=item_id,
        request_id=request_id,
        revision_id=revision_id,
        action_outcome=outcome,
        sanitized_reason=reason,
        operation_id=operation_id,
        correlation_id=operation_id,
    )


@router.get(
    "/github-work-items/{item_id}/approval-requests",
    response_model=list[GithubApprovalRequestResponse] | list[RedactedGithubApprovalRequestResponse],
)
async def list_github_work_item_initial_approvals(
    item_id: int,
    response: Response,
    limit: int = Query(default=50, ge=1, le=200),
    before_id: int | None = Query(default=None, gt=0),
    caller: ReadIdentity | None = Depends(require_agent_or_user),
    db: AsyncSession = Depends(get_db),
):
    item = await db.get(GithubWorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="work_item_not_found")
    scope = await db.get(TeamGithubScope, item.scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="scope_not_found")
    if isinstance(caller, MailAgentSession) and caller.team_preset_id != scope.preset_id:
        raise HTTPException(status_code=403, detail="not_team_member")
    query = select(GithubApprovalRequest).where(
        GithubApprovalRequest.work_item_id == item_id,
        GithubApprovalRequest.request_kind == "initial_plan",
    )
    if before_id is not None:
        query = query.where(GithubApprovalRequest.id < before_id)
    approvals = (
        await db.execute(query.order_by(GithubApprovalRequest.id.desc()).limit(limit))
    ).scalars().all()
    response.headers["Cache-Control"] = "no-store"
    history = [_approval_authority_response(approval) for approval in approvals]
    if isinstance(caller, (Principal, ActorReadIdentity)):
        # The nonce proves the current attempt, and the reason is free text. Both are for agents and the operator key.
        return [RedactedGithubApprovalRequestResponse(**row.model_dump(), details_redacted=True) for row in history]
    return history


@router.get(
    "/github-work-items/{item_id}/scope-revisions",
    response_model=list[GithubScopeRevisionResponse],
)
async def list_github_work_item_scope_revisions(
    item_id: int,
    principal: ReadIdentity | None = Depends(read_identity),
    db: AsyncSession = Depends(get_db),
):
    if principal is None:
        raise HTTPException(401, detail="signin_required")
    mail_principal = principal if isinstance(principal, MailAgentSession) else None
    member_read = isinstance(principal, ActorReadIdentity) or (
        isinstance(principal, Principal) and principal.role == "member"
    )
    item = await db.get(GithubWorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="work_item_not_found")
    scope = await db.get(TeamGithubScope, item.scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="scope_not_found")
    if mail_principal is not None and mail_principal.team_preset_id != scope.preset_id:
        raise HTTPException(status_code=403, detail="not_team_member")
    revisions = (
        await db.execute(
            select(GithubAttemptScopeRevision)
            .where(GithubAttemptScopeRevision.work_item_id == item.id)
            .order_by(
                GithubAttemptScopeRevision.dispatch_nonce,
                GithubAttemptScopeRevision.revision,
            )
        )
    ).scalars().all()
    revision_ids = [revision.id for revision in revisions]
    approvals = (
        (
            await db.execute(
                select(GithubApprovalRequest).where(
                    GithubApprovalRequest.scope_revision_id.in_(revision_ids)
                )
            )
        )
        .scalars()
        .all()
        if revision_ids
        else []
    )
    approval_by_revision_id = {
        approval.scope_revision_id: approval
        for approval in approvals
        if approval.scope_revision_id is not None
    }
    response = [
        _scope_revision_response(
            revision,
            include_commands=not member_read and (
                mail_principal is None
                or (
                    mail_principal.member_id == revision.owner_member_id
                    and mail_principal.team_slot_id == revision.owner_slot_id
                    and item.owner_slot_id == revision.owner_slot_id
                )
            ),
            approval=approval_by_revision_id.get(revision.id),
            effort=effort_limit_service.effort_view(item, scope),
        )
        for revision in revisions
    ]
    if member_read:
        # The writable approval context and free-form evidence can contain
        # private commands. Keep the existing full schema for privileged reads.
        return JSONResponse([
            {
                **revision.model_dump(mode="json", exclude={
                    "allowed_commands": True,
                    "tool_fallbacks": True,
                    "dispatch_nonce": True,
                    "summary": True,
                    "result_summary": True,
                    "cancellation_reason": True,
                    "evidence": True,
                    "approval_request": {"dispatch_nonce", "reason"},
                }),
                "details_redacted": True,
            }
            for revision in response
        ])
    return response


@router.post(
    "/github-work-items/{item_id}/approval-requests/{request_id}/cancel",
    response_model=GithubApprovalRequestResponse,
)
async def cancel_github_work_item_initial_approval(
    item_id: int,
    request_id: int,
    request: GithubInitialApprovalCancelRequest,
    db: AsyncSession = Depends(get_db),
    write_context: dict | None = Depends(operator_write_context),
):
    try:
        # C09: the service records the applied fact with its guarded
        # mutation; an exact replay records nothing.
        approval = await cancel_stranded_initial_approval(
            db,
            work_item_id=item_id,
            request_id=request_id,
            dispatch_nonce=request.dispatch_nonce,
            reason=request.reason,
            actor=_write_actor(write_context),
        )
        return _approval_authority_response(approval)
    except GithubApprovalError as exc:
        await db.rollback()
        if exc.status_code != 404:
            await _observe_refusal(
                db,
                event_kind="recovery_cancellation",
                source="agent_teams.cancel_github_work_item_initial_approval",
                actor=_write_actor(write_context),
                code=exc.detail,
                item_id=item_id,
                request_id=request_id,
            )
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post(
    "/github-work-items/{item_id}/continuation-requests/{request_id}/cancel",
    response_model=GithubApprovalRequestResponse,
)
async def cancel_github_work_item_continuation_request(
    item_id: int,
    request_id: int,
    principal: MailAgentSession | None = Depends(route_mail_session),
    db: AsyncSession = Depends(get_db),
    write_context: dict | None = Depends(operator_write_context),
):
    approval = await db.get(GithubApprovalRequest, request_id)
    if (
        approval is None
        or approval.work_item_id != item_id
        or approval.request_kind != "continuation"
    ):
        raise HTTPException(status_code=404, detail="approval_request_not_found")
    # C08: the operator route and the authenticated requester act as
    # themselves. The service records one fact only for a changed request.
    actor = _write_actor(write_context) if principal is None else _session_actor(principal)
    try:
        if principal is None:
            cancelled, _changed = await github_approval_service._cancel_authorized(
                db,
                approval,
                actor=actor,
            )
        else:
            cancelled, _changed = await github_approval_service.cancel(
                db,
                approval,
                requester_member_id=principal.member_id,
                actor=actor,
            )
        return _approval_authority_response(cancelled)
    except GithubApprovalError as exc:
        await _observe_refusal(
            db,
            event_kind="request_cancellation",
            source="agent_teams.cancel_github_work_item_continuation_request",
            actor=actor,
            code=exc.detail,
            item_id=item_id,
            request_id=request_id,
        )
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post(
    "/github-work-items/{item_id}/scope-revisions/{revision_number}/checkpoint-release",
    response_model=GithubScopeRevisionResponse,
)
async def release_github_recovery_checkpoint(
    item_id: int,
    revision_number: int,
    request: GithubRecoveryCheckpointReleaseRequest,
    db: AsyncSession = Depends(get_db),
    write_context: dict | None = Depends(operator_write_context),
):
    item = await db.get(GithubWorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="work_item_not_found")
    try:
        revision = await github_approval_service.release_recovery_checkpoint(
            db,
            item,
            revision_number=revision_number,
            dispatch_nonce=request.dispatch_nonce,
            approval_request_id=request.approval_request_id,
            stage=request.stage,
            actor=_write_actor(write_context),
        )
    except GithubApprovalError as exc:
        # C09: stale stage, lease, approval and CAS refusals are recorded;
        # the refused release never changes the hold.
        await _observe_refusal(
            db,
            event_kind="recovery_checkpoint_release",
            source="agent_teams.release_github_recovery_checkpoint",
            actor=_write_actor(write_context),
            code=exc.detail,
            item_id=item_id,
        )
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return _scope_revision_response(revision)


@router.post(
    "/github-work-items/{item_id}/scope-revisions/{revision_number}/cancel",
    response_model=GithubWorkItemResponse,
)
async def cancel_active_github_work_item_scope_revision(
    item_id: int,
    revision_number: int,
    request: GithubActiveContinuationCancelRequest,
    db: AsyncSession = Depends(get_db),
    write_context: dict | None = Depends(operator_write_context),
):
    item = await db.get(GithubWorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="work_item_not_found")
    try:
        # C07/C09: the service records the applied action fact in the
        # cancellation transaction and the notice result separately. The
        # returned changed flag distinguishes the first cancellation from a
        # replay, which records no second action fact.
        await github_approval_service.cancel_active_continuation(
            db,
            item,
            revision_number=revision_number,
            dispatch_nonce=request.dispatch_nonce,
            reason=request.reason,
            actor=_write_actor(write_context),
        )
    except ActiveCancellationNoticeError as exc:
        # The cancellation is committed; only its notice failed and the
        # service already recorded that result.
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except GithubApprovalError as exc:
        await _observe_refusal(
            db,
            event_kind="recovery_cancellation",
            source="agent_teams.cancel_active_github_work_item_scope_revision",
            actor=_write_actor(write_context),
            code=exc.detail,
            item_id=item_id,
        )
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except MailDeliveryIntegrityError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return await _reload_work_item_response(db, item_id)


@router.post(
    "/github-work-items/{item_id}/scope-revisions/{revision_number}/ack",
    response_model=GithubWorkItemResponse,
)
async def acknowledge_github_work_item_scope_revision(
    item_id: int,
    revision_number: int,
    request: GithubContinuationAckRequest,
    session: MailAgentSession | None = Depends(mail_session),
    db: AsyncSession = Depends(get_db),
):
    if session is None:
        raise HTTPException(status_code=401, detail="session_token_required")
    slot_id = require_session_slot(session)
    item = await db.get(GithubWorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="work_item_not_found")
    scope = await db.get(TeamGithubScope, item.scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="scope_not_found")
    revision = (
        await db.execute(
            select(GithubAttemptScopeRevision).where(
                GithubAttemptScopeRevision.work_item_id == item.id,
                GithubAttemptScopeRevision.dispatch_nonce == request.dispatch_nonce,
                GithubAttemptScopeRevision.revision == revision_number,
            )
        )
    ).scalar_one_or_none()
    if revision is None:
        raise HTTPException(status_code=404, detail="scope_revision_not_found")
    # Captured before any await; a refusal may roll back and expire rows.
    ack_scope_id = item.scope_id
    ack_revision_id = revision.id
    ack_actor = _session_actor(session)
    try:
        await github_dispatch_service.activate_continuation_revision(
            db,
            item,
            scope,
            revision,
            authenticated_owner_member_id=session.member_id,
            authenticated_owner_slot_id=slot_id,
            dispatch_nonce=request.dispatch_nonce,
            lease_token=request.lease_token,
            actor=ack_actor,
        )
    except GithubAppAuthError as exc:
        raise HTTPException(status_code=409, detail=exc.code) from exc
    except GithubClientResponseError as exc:
        raise HTTPException(status_code=409, detail="github_snapshot_invalid") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="github_snapshot_failed") from exc
    except ValueError as exc:
        detail = str(exc)
        # C09: an authenticated owner ACK refusal is recorded for the actual
        # revision; the attempt is unchanged.
        await _observe_refusal(
            db,
            event_kind="continuation_ack",
            source="agent_teams.acknowledge_github_work_item_scope_revision",
            actor=ack_actor,
            code=detail,
            scope_id=ack_scope_id,
            item_id=item_id,
            revision_id=ack_revision_id,
        )
        status_code = 403 if detail in {"not_item_owner", "lease_token_mismatch"} else 409
        raise HTTPException(status_code=status_code, detail=detail) from exc
    return await _reload_work_item_response(db, item_id)


@router.post(
    "/github-work-items/{item_id}/claim-continuation",
    response_model=GithubWorkItemContinuationResponse,
)
async def claim_github_work_item_continuation(
    item_id: int,
    response: Response,
    session: MailAgentSession | None = Depends(mail_session),
    db: AsyncSession = Depends(get_db),
):
    if session is None:
        raise HTTPException(status_code=401, detail="session_token_required")
    slot_id = require_session_slot(session)
    item = await db.get(GithubWorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="work item not found")
    if item.owner_slot_id != slot_id:
        raise HTTPException(status_code=403, detail="not_item_owner")
    owner_member = await github_dispatch_service._owner_member(db, item)
    if owner_member is None or owner_member.id != session.member_id:
        raise HTTPException(status_code=403, detail="not_item_owner")
    scope = await db.get(TeamGithubScope, item.scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="GitHub scope not found")
    workspace = await github_workspace_service.get_leased_workspace(db, item.id)
    if workspace is not None:
        if session.bound_pane_pid is None or session.bound_pane_proc_start is None:
            raise HTTPException(status_code=403, detail="bind_unverifiable")
        now = datetime.utcnow()
        current_member = aliased(MailTeamMember)
        newer_member = aliased(MailTeamMember)
        current_owner_exists = exists(
            select(GithubWorkItem.id).where(
                GithubWorkItem.id == item.id,
                GithubWorkItem.owner_slot_id == slot_id,
                exists(
                    select(current_member.id).where(
                        current_member.id == session.member_id,
                        current_member.team_slot_id == slot_id,
                        ~exists(
                            select(newer_member.id).where(
                                newer_member.team_slot_id == current_member.team_slot_id,
                                or_(
                                    newer_member.updated_at > current_member.updated_at,
                                    and_(
                                        newer_member.updated_at
                                        == current_member.updated_at,
                                        newer_member.id > current_member.id,
                                    ),
                                ),
                            )
                        ),
                    )
                ),
            )
        )
        claimed = await db.execute(
            update(GithubWorkspace)
            .where(
                GithubWorkspace.id == workspace.id,
                GithubWorkspace.scope_id == item.scope_id,
                GithubWorkspace.leased_item_id == item.id,
                GithubWorkspace.lease_token == workspace.lease_token,
                current_owner_exists,
            )
            .values(
                leased_owner_pid=session.bound_pane_pid,
                leased_owner_proc_start=session.bound_pane_proc_start,
                lease_last_owner_contact_at=now,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount != 1:
            await db.rollback()
            raise HTTPException(status_code=409, detail="continuation_context_changed")
    preset = await db.get(AgentTeamPreset, scope.preset_id)
    leader = github_dispatch_service._leader_slot(
        list(
            (
                await db.execute(
                    select(AgentTeamSlot)
                    .where(AgentTeamSlot.preset_id == scope.preset_id)
                    .order_by(AgentTeamSlot.position, AgentTeamSlot.id)
                )
            ).scalars().all()
        ), preset.leader_slot_id if preset is not None else None
    )
    leader_member = (
        await github_dispatch_service._slot_member(db, leader.id)
        if leader is not None
        else None
    )
    active_revision = None
    if item.active_scope_revision > 0 and item.dispatch_nonce is not None:
        active_revision = (
            await db.execute(
                select(GithubAttemptScopeRevision).where(
                    GithubAttemptScopeRevision.work_item_id == item.id,
                    GithubAttemptScopeRevision.dispatch_nonce == item.dispatch_nonce,
                    GithubAttemptScopeRevision.revision == item.active_scope_revision,
                )
            )
        ).scalar_one_or_none()
    pending_approval = (
        await db.execute(
            select(GithubApprovalRequest).where(
                GithubApprovalRequest.work_item_id == item.id,
                GithubApprovalRequest.status == "pending",
            )
        )
    ).scalar_one_or_none()
    pending_revision = None
    if pending_approval is not None and pending_approval.scope_revision_id is not None:
        pending_revision = await db.get(
            GithubAttemptScopeRevision,
            pending_approval.scope_revision_id,
        )
    elif active_revision is None:
        pending_revision = (
            await db.execute(
                select(GithubAttemptScopeRevision)
                .where(
                    GithubAttemptScopeRevision.work_item_id == item.id,
                    GithubAttemptScopeRevision.dispatch_nonce == item.dispatch_nonce,
                    GithubAttemptScopeRevision.status == "approved",
                )
                .order_by(GithubAttemptScopeRevision.revision.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    revision_count, failed_head_count = (
        await db.execute(
            select(
                func.count(GithubAttemptScopeRevision.id),
                func.coalesce(func.sum(GithubAttemptScopeRevision.failed_head_count), 0),
            ).where(
                GithubAttemptScopeRevision.work_item_id == item.id,
                GithubAttemptScopeRevision.dispatch_nonce == item.dispatch_nonce,
            )
        )
    ).one()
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
    elif workspace is None:
        continuation_block_code = "workspace_lease_required"
    elif (
        revision_count >= scope.max_continuation_revisions
        or failed_head_count >= scope.max_continuation_failed_heads
    ):
        continuation_block_code = "continuation_budget_exhausted"
    else:
        continuation_block_code = None
    effort_view = effort_limit_service.effort_view(item, scope)
    result = GithubWorkItemContinuationResponse(
        work_item_id=item.id,
        issue_number=item.issue_number,
        issue_title=item.issue_title,
        issue_url=item.issue_url,
        issue_type=item.issue_type,
        repo_owner=scope.repo_owner,
        repo_name=scope.repo_name,
        dispatch_status=item.dispatch_status,
        attempt_phase=item.attempt_phase,
        active_scope_revision=item.active_scope_revision,
        approval_round_count=item.approval_round_count,
        dispatch_nonce=item.dispatch_nonce,
        dispatch_head_ref=item.dispatch_head_ref,
        workspace_path=workspace.path if workspace is not None else None,
        lease_token=workspace.lease_token if workspace is not None else None,
        leader_member_id=leader_member.id if leader_member is not None else None,
        status_note=_work_item_status_note(item),
        active_revision=(
            _scope_revision_response(active_revision, effort=effort_view, current_view=True)
            if active_revision is not None
            else None
        ),
        pending_approval=(
            _approval_authority_response(pending_approval)
            if pending_approval is not None
            else None
        ),
        pending_revision=(
            _scope_revision_response(pending_revision, effort=effort_view)
            if pending_revision is not None
            else None
        ),
        continuation_block_code=continuation_block_code,
        review_rework_guidance=github_dispatch_service.review_rework_guidance(item),
        continuation_budget={
            "max_revisions": scope.max_continuation_revisions,
            "used_revisions": int(revision_count),
            "max_failed_heads": scope.max_continuation_failed_heads,
            "used_failed_heads": int(failed_head_count),
            "max_failed_heads_per_revision": scope.max_failed_heads_per_revision,
            "max_paths": scope.max_scope_paths,
            "max_commands": scope.max_scope_commands,
        },
        effort=effort_view,
    )
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return result


_CONFIGURATION_OBSERVATION_PRESET_LIMIT = 64
_CONFIGURATION_OBSERVATION_SCOPE_LIMIT = 256
_CONFIGURATION_OBSERVATION_SLOT_LIMIT = 64


@router.get("/configuration-observation")
async def read_configuration_observation(
    _operator: None = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    """Bounded bulk configuration observation for overlap review. Read-only.

    Row bounds keep the read finite. An incomplete or failed read is reported
    as incomplete and must block readiness without omitting observed rows.
    """
    observed_at = datetime.now(timezone.utc).isoformat()
    complete = True
    presets: list = []
    scopes: list = []
    scope_payload: list = []
    try:
        presets = list((await db.scalars(
            select(AgentTeamPreset)
            .order_by(AgentTeamPreset.id)
            .limit(_CONFIGURATION_OBSERVATION_PRESET_LIMIT + 1)
        )).all())
        if len(presets) > _CONFIGURATION_OBSERVATION_PRESET_LIMIT:
            complete = False
            presets = presets[:_CONFIGURATION_OBSERVATION_PRESET_LIMIT]
        # Nested roster projection is bounded by the per-preset query itself.
        # No count step exists, so concurrent roster growth cannot widen work.
        hydrate_presets = list(presets)
        preset_ids = [preset.id for preset in presets]
        scopes = list((await db.scalars(
            select(TeamGithubScope)
            .where(TeamGithubScope.preset_id.in_(preset_ids))
            .order_by(TeamGithubScope.id)
            .limit(_CONFIGURATION_OBSERVATION_SCOPE_LIMIT + 1)
        )).all()) if preset_ids else []
        if len(scopes) > _CONFIGURATION_OBSERVATION_SCOPE_LIMIT:
            complete = False
            scopes = scopes[:_CONFIGURATION_OBSERVATION_SCOPE_LIMIT]
        scope_payload = [_scope_response(scope) for scope in scopes]
    except Exception:
        # Partial failure: keep the rows already observed and mark incomplete.
        return {
            "observed_at": observed_at,
            "complete": False,
            "presets": [],
            "scopes": [_scope_response(scope) for scope in scopes],
        }
    incomplete_presets: list = []
    try:
        preset_payload = []
        for preset in hydrate_presets:
            bounded_slots, bound_hit = await agent_team_service.bounded_slots_for_preset(
                db, preset.id, _CONFIGURATION_OBSERVATION_SLOT_LIMIT)
            if bound_hit:
                complete = False
                incomplete_presets.append({
                    "id": preset.id,
                    "roster_omitted": True,
                    "slot_bound": _CONFIGURATION_OBSERVATION_SLOT_LIMIT,
                })
                continue
            preset_payload.append(AgentTeamPresetResponse(
                id=preset.id,
                name=preset.name,
                description=preset.description,
                created_by=preset.created_by,
                created_at=preset.created_at,
                updated_at=preset.updated_at,
                autonomy_enabled=preset.autonomy_enabled,
                leader_slot_id=preset.leader_slot_id,
                slots=[agent_team_service._slot_response(slot) for slot in bounded_slots],
            ))
    except Exception:
        # Preset projection failed; the observed scopes are preserved truthfully.
        return {
            "observed_at": observed_at,
            "complete": False,
            "presets": [],
            "incomplete_presets": incomplete_presets,
            "scopes": scope_payload,
        }
    return {
        "observed_at": observed_at,
        "complete": complete,
        "presets": preset_payload,
        "incomplete_presets": incomplete_presets,
        "scopes": scope_payload,
    }


@router.get("/presets", response_model=AgentTeamPresetListResponse)
async def list_presets(db: AsyncSession = Depends(get_db), request: Request = None):
    scope = read_team_scope(request)
    presets = await agent_team_service.list_presets(db)
    return AgentTeamPresetListResponse(
        presets=[preset for preset in presets if scope is None or preset.id in scope],
    )


@router.post("/presets", response_model=AgentTeamPresetResponse)
async def create_preset(
    request: AgentTeamPresetCreate,
    db: AsyncSession = Depends(get_db),
    http_request: Request = None,
):
    try:
        principal = route_principal(http_request) if http_request is not None else None
        return await agent_team_service.create_preset(db, request, principal=principal)
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.post("/presets/from-agent-mail", response_model=AgentTeamPresetResponse)
async def create_preset_from_agent_mail(
    request: AgentTeamCreateFromMailRequest,
    http_request: Request,
    db: AsyncSession = Depends(get_db),
):
    try:
        return await agent_team_service.create_from_agent_mail(db, request, principal=route_principal(http_request))
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.post("/presets/from-agent-bridge", response_model=AgentTeamPresetResponse)
async def create_preset_from_agent_bridge(
    request: AgentTeamCreateFromBridgeRequest,
    http_request: Request,
    db: AsyncSession = Depends(get_db),
):
    try:
        return await agent_team_service.create_from_agent_bridge(db, request, principal=route_principal(http_request))
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.get("/presets/{preset_id}", response_model=AgentTeamPresetResponse)
async def get_preset(preset_id: int, db: AsyncSession = Depends(get_db)):
    try:
        return await agent_team_service.get_preset(db, preset_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/presets/{preset_id}/summary", response_model=AgentTeamSummaryResponse)
async def get_team_summary(
    request: Request,
    preset_id: int,
    response: Response,
    scope_id: int | None = Query(None, ge=1),
    provider: str | None = Query(None, min_length=1, max_length=64),
    work_item_id: int | None = Query(None, ge=1),
    maintainer_after: int | None = Query(None, ge=1, le=2**63 - 1),
    force: bool = False,
    db: AsyncSession = Depends(get_db),
    visibility: tuple = Depends(factory_read_visibility),
):
    response.headers["Cache-Control"] = "no-store"
    if work_item_id is not None and (scope_id is not None or provider is not None or maintainer_after is not None):
        raise HTTPException(status_code=422, detail="invalid_filter")
    # Optional Needs-you filters (#1141) use the same checks as the factory filters.
    if provider is not None and provider not in {p.id for p in get_providers()}:
        raise HTTPException(status_code=422, detail="invalid_filter")
    if scope_id is not None and await db.get(TeamGithubScope, scope_id) is None:
        raise HTTPException(status_code=404, detail="resource_not_found")
    try:
        if work_item_id is not None:
            result = await agent_team_summary_service.for_work_item(db, preset_id, work_item_id, force=force)
        else:
            result = await agent_team_summary_service.needs_you(
                db, preset_id, scope_id=scope_id, provider=provider, force=force,
                reader=await _dependency_reader(request, db, visibility))
    except (TeamSummaryBusy, TimeoutError) as error:
        detail = "observation_busy" if isinstance(error, TeamSummaryBusy) else "observation_timeout"
        raise HTTPException(status_code=503, detail=detail, headers={"Retry-After": "10"}) from error
    if result is None:
        detail = "resource_not_found" if work_item_id is not None else "preset_not_found"
        raise HTTPException(status_code=404, detail=detail)
    identity = read_identity(request)
    if work_item_id is None and isinstance(identity, Principal) and identity.credential == "session":
        from app.services.maintainer_messages import director_attention
        from app.services.supervisor_ownership import is_active_team_director

        if identity.role == "admin" or await is_active_team_director(db, preset_id, identity.user_id):
            notices, next_cursor = await director_attention(db, preset_id, now=datetime.utcnow(), after=maintainer_after or 0)
            result = result.model_copy(update={
                "maintainer_attention": [MaintainerAttention(**row) for row in notices],
                "maintainer_attention_next": next_cursor,
            })
    return result


@router.get("/presets/{preset_id}/activity", response_model=AgentTeamActivityResponse)
async def get_team_activity(preset_id: int, response: Response, db: AsyncSession = Depends(get_db)):
    try:
        await agent_team_service.get_preset(db, preset_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    response.headers["Cache-Control"] = "no-store"
    return await observe_team(db, preset_id, record_input_waits=False)


@router.patch("/presets/{preset_id}", response_model=AgentTeamPresetResponse)
async def update_preset(
    preset_id: int,
    request: AgentTeamPresetUpdate,
    _operator: None = Depends(route_authority_identity),
    db: AsyncSession = Depends(get_db),
    write_context: dict | None = Depends(operator_write_context),
):
    try:
        response = await agent_team_service.update_preset(
            db,
            preset_id,
            actor=_write_actor(write_context),
            name=request.name,
            description=request.description,
            autonomy_enabled=request.autonomy_enabled,
            work_settings=TeamWorkSettings.model_validate(
                request.model_dump(include=set(TeamWorkSettings.model_fields), exclude_unset=True)),
            **({"parent_issue_url": request.parent_issue_url}
               if "parent_issue_url" in request.model_fields_set else {}),
            **{field: getattr(request, field) for field in ("backlog_milestone", "planned_decisions",
                    "leader_ack_timeout_seconds", "leader_ack_max_wait_seconds")
               if field in request.model_fields_set},
        )
    except ValueError as exc:
        if str(exc) == "leader_assignment_required":
            # C09: an authenticated autonomy refusal is recorded for its team;
            # the policy is unchanged.
            await _observe_refusal(
                db,
                event_kind="policy_change",
                source="agent_team_service.update_preset",
                actor=_write_actor(write_context),
                code="leader_assignment_required",
                team_preset_id=preset_id,
            )
        raise _bad_request(exc) from exc
    if request.autonomy_enabled is not None:
        await _sync_github_jobs(db)
    return response


@router.put("/presets/{preset_id}/dispatch-pause", response_model=AgentTeamPresetResponse)
async def set_team_dispatch_pause(
    preset_id: int,
    request: AgentTeamDispatchPauseRequest,
    db: AsyncSession = Depends(get_db),
    write_context: dict = Depends(operator_write_context),
):
    try:
        return await agent_team_service.set_dispatch_pause(
            db, preset_id, paused=request.paused, reason=request.reason, actor=_write_actor(write_context),
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.get("/presets/{preset_id}/work-settings", response_model=TeamWorkSettingsResponse)
async def read_team_work_settings(
    preset_id: int,
    limit: int = Query(25, ge=1, le=100),
    before_id: int | None = Query(None, ge=1, le=2**63 - 1),
    _operator: None = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    from app.services import factory_audit_service as audit

    preset = await db.get(AgentTeamPreset, preset_id)
    if preset is None:
        raise HTTPException(status_code=404, detail="Agent team preset not found")
    key = await audit.current_context_key(db, "team", preset_id)
    events = []
    if key is not None:
        query = select(FactoryAuditEvent).where(
            FactoryAuditEvent.team_context_key == key,
            FactoryAuditEvent.event_kind == "policy_change",
            FactoryAuditEvent.source == TEAM_WORK_SETTINGS_AUDIT_SOURCE,
            FactoryAuditEvent.action_outcome == "applied",
        )
        if before_id is not None:
            query = query.where(FactoryAuditEvent.id < before_id)
        events = (await db.scalars(query.order_by(FactoryAuditEvent.id.desc()).limit(limit + 1))).all()
    names = TeamWorkSettings.model_fields
    history = [
        dict(event_id=event.id, occurred_at=event.occurred_at, actor_kind=event.actor_kind,
             actor_reference=event.actor_reference, via=event.via, reason=event.sanitized_reason,
             changes={name: {"before": event.before_values[name], "after": event.after_values[name]}
                      for name in names if name in (event.before_values or {}) and name in (event.after_values or {})},
             redacted_fields=[])
        for event in events[:limit]
    ]
    return dict(overrides={name: getattr(preset, name) for name in names},
                defaults={name: getattr(settings, name) for name in names}, history=history,
                next_before_id=events[limit - 1].id if len(events) > limit else None)


@router.put("/presets/{preset_id}/leader", response_model=AgentTeamPresetResponse)
async def set_preset_leader(
    preset_id: int,
    request: AgentTeamLeaderUpdateRequest,
    db: AsyncSession = Depends(get_db),
    write_context: dict | None = Depends(operator_write_context),
):
    try:
        return await agent_team_service.set_leader(
            db,
            preset_id,
            leader_slot_id=request.leader_slot_id,
            expected_leader_slot_id=request.expected_leader_slot_id,
            expected_updated_at=request.expected_updated_at,
            reason=request.reason,
            actor=_write_actor(write_context),
        )
    except ValueError as exc:
        code = str(exc)
        status = 404 if code == "team_not_found" else 409
        if status == 409:
            # C09: a stale Leader CAS or guard refusal records its rejected
            # outcome for the actual team; the Leader is never changed.
            await _observe_refusal(
                db,
                event_kind="leader_assignment",
                source="agent_teams.set_preset_leader",
                actor=_write_actor(write_context),
                code=code,
                team_preset_id=preset_id,
            )
        raise HTTPException(status_code=status, detail={"code": code}) from exc


@router.delete("/presets/{preset_id}", status_code=204)
async def delete_preset(
    preset_id: int,
    db: AsyncSession = Depends(get_db),
):
    try:
        await agent_team_service.delete_preset(db, preset_id)
        await _sync_github_jobs(db)
        return Response(status_code=204)
    except TeamDeletionConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail={"message": str(exc), "block_code": exc.block_code, "blockers": exc.blockers},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get(
    "/presets/{preset_id}/github-scopes",
    response_model=TeamGithubScopeListResponse,
)
async def list_github_scopes(preset_id: int, db: AsyncSession = Depends(get_db)):
    try:
        await agent_team_service.require_preset_row(db, preset_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    scopes = (
        await db.execute(
            select(TeamGithubScope)
            .where(TeamGithubScope.preset_id == preset_id)
            .order_by(TeamGithubScope.repo_owner, TeamGithubScope.repo_name, TeamGithubScope.id)
        )
    ).scalars().all()
    return TeamGithubScopeListResponse(scopes=[
        _scope_response(scope, await github_verification_service.auto_merges_last_24h(db, scope.id))
        for scope in scopes
    ])


async def stage_github_scope(
    db: AsyncSession, preset_id: int, request: TeamGithubScopeCreate,
) -> TeamGithubScope:
    """Create the scope in the caller's transaction, without activating jobs."""
    try:
        await agent_team_service.require_preset_row(db, preset_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    scope = TeamGithubScope(preset_id=preset_id, repo_owner="", repo_name="", repo_path="")
    _apply_scope_create(scope, request)
    if scope.github_auth_mode == "app" and scope.enabled:
        scope.github_app_installation_id = await _resolve_scope_app_installation(scope)
    db.add(scope)
    await db.flush()
    return scope


@router.post(
    "/presets/{preset_id}/github-scopes",
    response_model=TeamGithubScopeResponse,
)
async def create_github_scope(
    preset_id: int,
    request: TeamGithubScopeCreate,
    _operator: None = Depends(route_authority_identity),
    db: AsyncSession = Depends(get_db),
):
    try:
        scope = await stage_github_scope(db, preset_id, request)
        await db.commit()
        await db.refresh(scope)
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="GitHub scope already exists for this repo") from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    if scope.enabled:
        from app.services.dispatch_workspace_provisioning import ensure_dispatch_capacity

        await ensure_dispatch_capacity(db, scope.id, _reserve_scope_writer)
        await db.refresh(scope)
    await _sync_github_jobs(db)
    return _scope_response(
        scope, await github_verification_service.auto_merges_last_24h(db, scope.id))


@router.get("/github-scopes/{scope_id}/settings", response_model=TeamGithubScopeSettingsResponse)
async def read_github_scope_settings(
    scope_id: int,
    limit: int = Query(25, ge=1, le=100),
    before_id: int | None = Query(None, ge=1, le=2**63 - 1),
    _identity=Depends(require_user_or_legacy_operator),
    db: AsyncSession = Depends(get_db),
):
    from app.services import factory_audit_service as audit

    scope = await db.get(TeamGithubScope, scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="GitHub scope not found")
    definition = TeamGithubScopeCreate.model_json_schema()
    plan_limit = definition["properties"]["max_plan_estimate_minutes"]
    plan_limit["maximum"] = scope.max_item_effort_minutes
    plan_limit["default"] = min(plan_limit["default"], scope.max_item_effort_minutes)
    scope_context = await audit.current_context_key(db, "scope", scope_id)
    records = []
    if scope_context is not None:
        query = select(FactoryAuditEvent).where(
            FactoryAuditEvent.scope_context_key == scope_context,
            FactoryAuditEvent.event_kind == "policy_change",
            FactoryAuditEvent.source == "agent_teams.update_github_scope",
            FactoryAuditEvent.action_outcome == "applied",
            or_(
                cast(FactoryAuditEvent.before_values, String) != cast(FactoryAuditEvent.after_values, String),
                func.json_array_length(FactoryAuditEvent.context_snapshot["scope_changed_fields"]) > 0,
            ),
        )
        if before_id is not None:
            query = query.where(FactoryAuditEvent.id < before_id)
        records = (await db.scalars(query.order_by(FactoryAuditEvent.id.desc()).limit(limit + 1))).all()
    history = []
    for record in records[:limit]:
        before = record.before_values or {}
        after = record.after_values or {}
        changes = {
            name: {"before": before[name], "after": after[name]}
            for name in before.keys() & after.keys() if before[name] != after[name]
        }
        recorded_fields = (record.context_snapshot or {}).get("scope_changed_fields", [])
        redacted_fields = sorted(set(recorded_fields) - changes.keys())
        if changes or redacted_fields:
            history.append(dict(event_id=record.id, occurred_at=record.occurred_at,
                actor_kind=record.actor_kind, actor_reference=record.actor_reference,
                via=record.via, reason=record.sanitized_reason, changes=changes, redacted_fields=redacted_fields))
    definitions = definition["properties"] | TeamGithubScopeSafetyBounds.model_json_schema()["properties"]
    definitions["continuation_allowed_reasons"]["choices"] = sorted(CONTINUABLE_ESCALATIONS)
    definitions["verifier_roles"]["default_head_roles"] = list(DEFAULT_HEAD_VERIFIER_ROLES)
    return dict(definitions=definitions, required=definition["required"], history=history,
                next_before_id=records[limit - 1].id if len(records) > limit else None)


def _widens_safety_bound(name, before, after):
    if name == "continuation_allowed_reasons":
        return bool(set(CONTINUABLE_ESCALATIONS if after is None else after)
                    - set(CONTINUABLE_ESCALATIONS if before is None else before))
    if name == "verifier_roles":
        if after is None:
            return before is not None  # The named revision path restores eligibility for every role.
        return bool(set(after) - set(DEFAULT_HEAD_VERIFIER_ROLES if before is None else before))
    return after is not None and after > before


@router.patch("/github-scopes/{scope_id}", response_model=TeamGithubScopeResponse)
async def update_github_scope(
    scope_id: int,
    request: TeamGithubScopeUpdate,
    _operator: None = Depends(route_authority_identity),
    db: AsyncSession = Depends(get_db),
    write_context: dict | None = Depends(operator_write_context),
):
    observed = await db.get(TeamGithubScope, scope_id)
    if observed is None:
        raise HTTPException(status_code=404, detail="GitHub scope not found")
    from app.services.dispatch_workspace_provisioning import dispatch_worktree_bindings, dispatch_worktrees_match_checkout

    try:
        observed_configuration = _scope_configuration(observed)
        proposed_owner = _clean_repo_part(request.repo_owner, "Repo owner") if request.repo_owner is not None else observed.repo_owner
        proposed_repo = _clean_repo_part(request.repo_name, "Repo name") if request.repo_name is not None else observed.repo_name
        proposed_repo_path = (agent_team_service.normalize_repo_path(request.repo_path)[0]
                              if request.repo_path is not None else observed.repo_path)
        repo_path_change = proposed_repo_path != observed.repo_path
        identity_change = (
            proposed_owner != observed.repo_owner
            or proposed_repo != observed.repo_name
            or repo_path_change
            or (request.base_ref is not None and _clean_required(request.base_ref, "Base ref") != observed.base_ref)
        )
        old_name, new_name = f"{observed.repo_owner}/{observed.repo_name}", f"{proposed_owner}/{proposed_repo}"
        only_name_change = new_name != old_name and not repo_path_change and (
            request.base_ref is None or _clean_required(request.base_ref, "Base ref") == observed.base_ref)
        auth_change = (
            request.github_auth_mode is not None
            and request.github_auth_mode != observed.github_auth_mode
        )
        target_auth_mode = request.github_auth_mode or observed.github_auth_mode
        target_enabled = observed.enabled if request.enabled is None else request.enabled
        resolve_app = target_auth_mode == "app" and target_enabled and (
            auth_change or identity_change or (not observed.enabled and target_enabled)
        )

        worktree_bindings = await dispatch_worktree_bindings(db, scope_id) if repo_path_change else ()
        # Remote discovery and Git probes must finish before reserving the SQLite writer.
        # Drop the read snapshot so the later reservation sees concurrent commits.
        await db.rollback()
        installation_id = None
        if resolve_app:
            installation_id = await _resolve_app_installation_for_repository(proposed_owner, proposed_repo)
        compatible_checkout = await dispatch_worktrees_match_checkout(worktree_bindings, proposed_repo_path)
        repository_id = await confirmed_number(db, github_client, old_name, new_name) if only_name_change else None

        scope = await _reserve_scope_writer(db, scope_id, actor=_write_actor(write_context))
        if _scope_configuration(scope) != observed_configuration:
            raise HTTPException(status_code=409, detail="scope_changed_during_app_lookup")
        bounds = request.model_dump(include=set(TeamGithubScopeSafetyBounds.model_fields), exclude_unset=True)
        bounds = {name: value for name, value in bounds.items()
                  if value is not None or name in {"continuation_allowed_reasons", "verifier_roles"}}
        increases = {
            name: {"before": getattr(scope, name), "after": value}
            for name, value in bounds.items() if _widens_safety_bound(name, getattr(scope, name), value)
        }
        if increases and request.confirm != "safety_bounds":
            raise HTTPException(status_code=400, detail={
                "code": "director_confirmation_required", "confirm": "safety_bounds", "increases": increases,
            })
        scope.max_scope_amendments = bounds.get("max_scope_amendments", scope.max_scope_amendments)
        scope.max_scope_amendment_requests = bounds.get("max_scope_amendment_requests", scope.max_scope_amendment_requests)
        scope.max_amendment_added_paths = bounds.get("max_amendment_added_paths", scope.max_amendment_added_paths)
        scope.max_companion_paths = bounds.get("max_companion_paths", scope.max_companion_paths)
        scope.continuation_allowed_reasons = bounds.get("continuation_allowed_reasons", scope.continuation_allowed_reasons)
        scope.verifier_roles = bounds.get("verifier_roles", scope.verifier_roles)
        # #3267: the same repository under its new name. Its waiting work stays, and its live records move along.
        renamed = repository_id is not None and await take_new_name(db, scope_id, old_name, new_name, repository_id)
        if identity_change and await _scope_identity_in_use(db, scope_id, may_wait=renamed):
            raise HTTPException(status_code=409, detail="scope_identity_in_use")
        if auth_change and await _scope_identity_in_use(db, scope_id):
            raise HTTPException(status_code=409, detail="scope_auth_in_use")
        effective_installation_change = (
            installation_id is not None and installation_id != scope.github_app_installation_id
        )
        if effective_installation_change and await _scope_identity_in_use(db, scope_id):
            # Effective App installation replacement is an authority change.
            # Active attempts, approvals and revisions block it even without a
            # workspace lease.
            raise HTTPException(status_code=409, detail="scope_auth_in_use")
        if (identity_change or auth_change or effective_installation_change) \
                and await _scope_residual_workspace_authority(db, scope_id):
            # Residual workspace authority blocks effective changes. Unchanged
            # safe resumes are not affected.
            raise HTTPException(status_code=409, detail="scope_workspace_authority_in_use")
        if repo_path_change:
            if worktree_bindings != await dispatch_worktree_bindings(db, scope_id):
                raise HTTPException(status_code=409, detail="scope_workspace_pool_changed")
            if not compatible_checkout:
                raise HTTPException(status_code=409, detail="scope_workspace_repository_mismatch")
        previously_enabled, previous_limit = scope.enabled, scope.max_concurrent_dispatched
        previous_repository = (scope.repo_owner.lower(), scope.repo_name.lower())
        _apply_scope_create(scope, request, normalized_repo_path=proposed_repo_path)
        if not renamed and (scope.repo_owner.lower(), scope.repo_name.lower()) != previous_repository:
            # #1337: a wait stores no repository. After a move it would name the new repository's issues.
            await db.execute(delete(GithubMilestoneWait).where(GithubMilestoneWait.scope_id == scope.id))
        if scope.github_auth_mode == "app":
            if installation_id is not None:
                scope.github_app_installation_id = installation_id
            elif identity_change:
                # A disabled App scope can retain its dispatch preference while
                # keeping the installation unresolved for later activation.
                scope.github_app_installation_id = None
        elif request.github_auth_mode is not None:
            scope.github_app_installation_id = None
        # A02: the policy event persists in the same transaction as the
        # policy change. An audit-write failure rolls back the change.
        from app.services import factory_audit_service as _audit
        _policy_before = dict(zip(_SCOPE_CONFIGURATION_FIELDS, observed_configuration))
        _policy_after = dict(zip(_SCOPE_CONFIGURATION_FIELDS, _scope_configuration(scope)))
        _policy_actor, _policy_at = _write_actor(write_context), datetime.now(timezone.utc)
        _policy_correlation = f"policy:scope:{scope.id}:{scope.updated_at.isoformat()}"
        await _audit.record_event(
            db,
            event_kind="policy_change",
            source="agent_teams.update_github_scope",
            occurred_at=_policy_at,
            actor=_policy_actor,
            scope_id=scope.id,
            context_snapshot={
                **_policy_event_snapshot(scope, request),
                "scope_changed_fields": [
                    name for name in (*TeamGithubScopeCreate.model_fields, *TeamGithubScopeSafetyBounds.model_fields)
                    if _policy_before.get(name) != _policy_after.get(name)
                ],
            },
            before_values=_policy_before,
            after_values=_policy_after,
            sanitized_reason=(request.reason or "").strip() or "scope configuration update",
            action_outcome="applied",
            correlation_id=_policy_correlation,
        )
        if _policy_before.get("max_item_effort_minutes") != scope.max_item_effort_minutes:
            # #1300: a Supervisor ceiling wait ends here only when its asked step now fits.
            await effort_limit_service.end_resolved_ceiling_waits(
                db, scope_id=scope.id, ceiling_before=_policy_before.get("max_item_effort_minutes"),
                ceiling_after=scope.max_item_effort_minutes, actor=_policy_actor,
                correlation_id=_policy_correlation, now=_policy_at)
        await db.commit()
        await db.refresh(scope)
    except HTTPException as exc:
        await db.rollback()
        # C09: guarded CAS and authority refusals record their rejected
        # outcome. _reserve_scope_writer already observed its own refusal.
        if exc.status_code == 409 and exc.detail != "scope_changed_during_update":
            await _observe_policy_rejection(db, str(exc.detail), scope_id=scope_id, actor=_write_actor(write_context))
        raise
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="GitHub scope already exists for this repo") from exc
    except OperationalError as exc:
        await db.rollback()
        await _observe_policy_rejection(
            db, "scope_changed_during_update", scope_id=scope_id, actor=_write_actor(write_context))
        raise HTTPException(status_code=409, detail="scope_changed_during_update") from exc
    except ValueError as exc:
        await db.rollback()
        raise _bad_request(exc) from exc
    except Exception:
        await db.rollback()
        raise
    if scope.enabled and (not previously_enabled or scope.max_concurrent_dispatched > previous_limit):
        from app.services.dispatch_workspace_provisioning import ensure_dispatch_capacity

        await ensure_dispatch_capacity(db, scope.id, _reserve_scope_writer)
        await db.refresh(scope)
    await _sync_github_jobs(db)
    return _scope_response(
        scope, await github_verification_service.auto_merges_last_24h(db, scope.id))


@router.patch(
    "/github-scopes/{scope_id}/continuation-policy",
    response_model=TeamGithubScopeResponse,
)
async def update_github_scope_continuation_policy(
    scope_id: int,
    request: TeamGithubContinuationPolicyUpdate,
    db: AsyncSession = Depends(get_db),
    write_context: dict | None = Depends(operator_write_context),
):
    scope = await db.get(TeamGithubScope, scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="GitHub scope not found")
    # C11: capture every setting this route changes, before and after.
    before_values = {
        field: getattr(scope, field) for field in _CONTINUATION_POLICY_FIELDS
    }
    scope.continuation_enabled = request.continuation_enabled
    scope.max_continuation_revisions = request.max_continuation_revisions
    scope.max_continuation_failed_heads = request.max_continuation_failed_heads
    scope.max_failed_heads_per_revision = request.max_failed_heads_per_revision
    scope.max_scope_paths = request.max_scope_paths
    scope.max_scope_commands = request.max_scope_commands
    after_values = {
        field: getattr(scope, field) for field in _CONTINUATION_POLICY_FIELDS
    }
    # A02: the policy event persists in the same transaction as the policy
    # change. An audit-write failure rolls back the change.
    from app.services import factory_audit_service as _audit
    await _audit.record_event(
        db,
        event_kind="policy_change",
        source="agent_teams.update_github_scope_continuation_policy",
        occurred_at=datetime.now(timezone.utc),
        actor=_write_actor(write_context),
        scope_id=scope.id,
        before_values=before_values,
        after_values=after_values,
        sanitized_reason="continuation policy update",
        action_outcome="applied",
        correlation_id=f"policy:continuation:{scope.id}",
    )
    await db.commit()
    await db.refresh(scope)
    return _scope_response(
        scope, await github_verification_service.auto_merges_last_24h(db, scope.id))


@router.get("/github-recovery-gate/active")
async def get_github_recovery_gate_active():
    return {"active": github_dispatch_scheduler.recovery_only_attempt is not None}


@router.get("/github-recovery-gate")
async def get_github_recovery_gate(
    _operator: None = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    attempt = github_dispatch_scheduler.recovery_only_attempt
    if attempt is None:
        return {"active": False}
    scope = await db.get(TeamGithubScope, attempt.scope_id)
    scheduler = github_dispatch_scheduler.scheduler
    scheduled_jobs = (
        {job.id for job in scheduler.get_jobs()}
        if scheduler is not None
        else set()
    )
    job_id = (
        github_dispatch_scheduler._job_id(scope.repo_owner, scope.repo_name)
        if scope is not None
        else None
    )
    return {
        "active": True,
        "scope_id": attempt.scope_id,
        "work_item_id": attempt.work_item_id,
        "pr_number": attempt.pr_number,
        "dispatch_nonce": attempt.dispatch_nonce,
        "head_ref": attempt.head_ref,
        "identity_matches": await github_dispatch_scheduler._recovery_only_target_current(
            db, attempt, require_autonomy=False
        ),
        "scheduler_running": bool(scheduler is not None and scheduler.running),
        "job_scheduled": job_id in scheduled_jobs,
    }


@router.delete("/github-scopes/{scope_id}", status_code=204)
async def delete_github_scope(
    scope_id: int,
    db: AsyncSession = Depends(get_db),
):
    scope = await db.get(TeamGithubScope, scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="GitHub scope not found")
    if await _scope_identity_in_use(db, scope_id):
        raise HTTPException(status_code=409, detail="scope_identity_in_use")
    await db.delete(scope)
    await db.commit()
    await _sync_github_jobs(db)
    return Response(status_code=204)


@router.get(
    "/github-scopes/{scope_id}/workspaces",
    response_model=GithubWorkspaceListResponse,
)
async def list_github_workspaces(
    scope_id: int,
    _operator: None = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    scope = await db.get(TeamGithubScope, scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="GitHub scope not found")
    workspaces = (
        await db.execute(
            select(GithubWorkspace)
            .where(GithubWorkspace.scope_id == scope_id)
            .order_by(GithubWorkspace.id)
        )
    ).scalars().all()
    return GithubWorkspaceListResponse(
        workspaces=[_workspace_response(workspace) for workspace in workspaces]
    )


_DIRECTOR_WORKSPACE_READ_TIMEOUT_SECONDS = 8


@router.get(
    "/github-scopes/{scope_id}/workspaces/readiness",
    response_model=GithubWorkspaceReadinessResponse,
)
async def get_github_workspace_readiness(
    scope_id: int,
    response: Response,
    identity: ReadIdentity | None = Depends(require_user_or_legacy_operator),
    db: AsyncSession = Depends(get_db),
):
    from app.services.supervisor_ownership import is_active_team_director

    response.headers["Cache-Control"] = "no-store"
    scope = await db.get(TeamGithubScope, scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="GitHub scope not found")
    if not isinstance(identity, Principal) or identity.role == "admin":
        return await read_workspace_readiness(db, scope)

    team_id = scope.preset_id
    if not await is_active_team_director(db, team_id, identity.user_id):
        raise HTTPException(status_code=403, detail={"code": "not_team_director"})
    try:
        async with asyncio.timeout(_DIRECTOR_WORKSPACE_READ_TIMEOUT_SECONDS):
            result = await read_workspace_readiness(db, scope, director_view=True)
    except WorkspaceReadinessLimitExceeded:
        raise HTTPException(status_code=409, detail={"code": "workspace_readiness_limit"}) from None
    except TimeoutError:
        raise HTTPException(status_code=503, detail={"code": "workspace_readiness_timeout"}) from None

    # The filesystem observation can outlast the grant. Read the current binding before returning it.
    await db.rollback()
    current_team = await db.scalar(select(TeamGithubScope.preset_id).where(TeamGithubScope.id == scope_id))
    if current_team != team_id or not await is_active_team_director(db, team_id, identity.user_id):
        raise HTTPException(status_code=403, detail={"code": "not_team_director"})
    return result


@router.post(
    "/github-scopes/{scope_id}/workspaces",
    response_model=GithubWorkspaceResponse,
    status_code=201,
)
async def create_github_workspace(
    scope_id: int,
    request: GithubWorkspaceCreate,
    db: AsyncSession = Depends(get_db),
):
    scope = await db.get(TeamGithubScope, scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="GitHub scope not found")
    if request.kind not in {"primary", "worktree"}:
        raise HTTPException(status_code=400, detail="Workspace kind must be primary or worktree")
    try:
        path, _ = agent_team_service.normalize_repo_path(request.path)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    existing = (
        await db.execute(select(GithubWorkspace).where(GithubWorkspace.path == path))
    ).scalar_one_or_none()
    if existing is not None:
        raise _conflict(
            "Workspace path already registered",
            block_code="workspace_path_registered",
        )
    dispatchable = (
        request.dispatchable
        if request.dispatchable is not None
        else request.kind == "worktree"
    )
    try:
        workspace = await github_workspace_service.register_workspace(
            db,
            scope,
            path,
            kind=request.kind,
            dispatchable=dispatchable,
            enabled=request.enabled,
        )
    except GithubWorkspaceError as exc:
        block_code = (
            exc.block_code
            if exc.block_code in _WORKSPACE_CONFLICT_CODES
            else "workspace_not_a_worktree"
        )
        raise _conflict(str(exc), block_code=block_code) from exc
    except IntegrityError as exc:
        await db.rollback()
        raise _conflict(
            "Workspace path already registered",
            block_code="workspace_path_registered",
        ) from exc
    return _workspace_response(workspace)


@router.post(
    "/github-scopes/{scope_id}/workspaces/{workspace_id}/reprobe",
    response_model=GithubWorkspaceResponse,
)
async def reprobe_github_workspace(
    scope_id: int,
    workspace_id: int,
    _operator: None = Depends(route_authority_identity),
    db: AsyncSession = Depends(get_db),
):
    scope = await db.get(TeamGithubScope, scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="GitHub scope not found")
    workspace = await db.get(GithubWorkspace, workspace_id)
    if workspace is None or workspace.scope_id != scope_id:
        raise HTTPException(status_code=404, detail="GitHub workspace not found")
    from app.services.dispatch_workspace_provisioning import automatic_provision_is_incomplete

    if automatic_provision_is_incomplete(workspace):
        raise _conflict(
            "Automatic workspace provisioning has not been verified",
            block_code="workspace_provision_incomplete",
        )
    if workspace.leased_item_id is not None:
        raise _conflict(
            "Workspace is currently leased",
            block_code="workspace_leased",
        )
    if workspace.kind == "primary":
        raise _conflict(
            "Primary workspaces are never reset",
            block_code="workspace_is_primary",
        )
    was_enabled = workspace.enabled
    try:
        await github_workspace_service.reset_workspace(db, scope, workspace)
    except GithubWorkspaceResetError as exc:
        workspace.enabled = was_enabled if exc.transient else False
        workspace.provision_error = str(exc)
        workspace.updated_at = datetime.utcnow()
        await db.commit()
        await operations_health_service.record_workspace_health(scope_id, workspace_id=workspace_id)
        raise _conflict(str(exc), block_code="workspace_reset_failed") from exc
    workspace.enabled = True
    workspace.provision_error = None
    workspace.updated_at = datetime.utcnow()
    await db.commit()
    await operations_health_service.record_workspace_health(scope_id, workspace_id=workspace_id)
    await db.refresh(workspace)
    return _workspace_response(workspace)


@router.post(
    "/github-scopes/{scope_id}/workspaces/{workspace_id}/force-release",
    response_model=GithubWorkspaceForceReleaseResponse,
)
async def force_release_github_workspace(
    scope_id: int,
    workspace_id: int,
    request: GithubWorkspaceForceReleaseRequest,
    db: AsyncSession = Depends(get_db),
    write_context: dict | None = Depends(operator_write_context),
):
    scope = await db.get(TeamGithubScope, scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="GitHub scope not found")
    workspace = await db.get(GithubWorkspace, workspace_id)
    if workspace is None or workspace.scope_id != scope_id:
        raise HTTPException(status_code=404, detail="GitHub workspace not found")
    actor = _write_actor(write_context)
    if workspace.leased_item_id is None:
        # C09: an authenticated operator refusal is recorded for the scope;
        # no item lease exists to bind.
        await _observe_refusal(
            db,
            event_kind="workspace_release",
            source="agent_teams.force_release_github_workspace",
            actor=actor,
            code="workspace_not_leased",
            scope_id=scope_id,
        )
        raise _conflict(
            "Workspace is not leased",
            block_code="workspace_not_leased",
        )

    released_item_id = workspace.leased_item_id
    inspected_lease_token = workspace.lease_token

    discarded_paths, unpushed_commits = await github_workspace_service.pending_work(
        scope, workspace
    )

    try:
        # C08: require_operator proved the shared operator role. Identity is
        # never derived from requested_by, the reason or another request field.
        released = await github_workspace_service.force_release_acquisition(
            db,
            actor_kind="operator",
            actor_session_id=actor["actor_session_id"],
            actor_via=actor.get("via"),
            workspace_id=workspace_id,
            scope_id=scope_id,
            item_id=released_item_id,
            expected_leased_at=request.expected_leased_at,
            lease_token=inspected_lease_token,
        )
    except GithubWorkspaceCredentialRevokeError as exc:
        raise HTTPException(status_code=503, detail=exc.block_code) from exc
    except GithubWorkspaceConfigError as exc:
        raise _conflict(
            "Workspace configuration could not be safely cleaned up; no lease was released.",
            block_code=exc.block_code,
        ) from exc
    if not released:
        await db.refresh(workspace)
        if workspace.leased_item_id is None:
            current = "the workspace is no longer leased"
        else:
            current = f"it now reports leased_at {format_utc_time(workspace.leased_at)}"
        raise _conflict(
            "The workspace lease changed between inspection and release, so "
            f"nothing was released. You confirmed leased_at "
            f"{format_utc_time(request.expected_leased_at)}, but {current}. "
            "Refresh the workspace and confirm again.",
            block_code="lease_changed",
        )

    logger.warning(
        "force-release workspace %s (item %s) by %s: %s; discarding: %s dirty "
        "path(s), %s unpushed commit(s)",
        workspace_id,
        released_item_id,
        request.requested_by or "unknown",
        request.reason,
        len((discarded_paths or "").splitlines()),
        unpushed_commits if unpushed_commits is not None else "unknown",
    )
    await db.refresh(workspace)
    return GithubWorkspaceForceReleaseResponse(
        workspace=_workspace_response(workspace),
        released_item_id=released_item_id,
        discarded_paths=discarded_paths,
        unpushed_commits=unpushed_commits,
    )


@router.put("/github-work-items/{work_item_id}/difficulty", response_model=IssueDifficultyProvenance)
async def set_director_issue_difficulty(
    work_item_id: int,
    request: IssueDifficultyWrite,
    write_context: dict = Depends(operator_write_context),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await set_issue_difficulty(db, work_item_id, request.difficulty, source="director", via=write_context["via"])
    except CoordinationError as exc:
        raise HTTPException(exc.status, detail=exc.code) from exc


@router.get(
    "/presets/{preset_id}/github-work-items",
    response_model=GithubWorkItemListResponse,
)
async def list_github_work_items(
    preset_id: int,
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    visibility: tuple = Depends(factory_read_visibility),
):
    try:
        await agent_team_service.require_preset_row(db, preset_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    rows = (
        await db.execute(
            select(
                GithubWorkItem,
                TeamGithubScope,
                GithubWorkspace.path,
                func.count().over().label("total"),
            )
            .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
            .outerjoin(GithubWorkspace, GithubWorkspace.leased_item_id == GithubWorkItem.id)
            .where(TeamGithubScope.preset_id == preset_id)
            .order_by(GithubWorkItem.updated_at.desc(), GithubWorkItem.id.desc())
            .limit(limit)
        )
    ).all()
    authority_by_item = await _load_work_item_authority(
        db,
        [item for item, _scope, _workspace_path, _total in rows],
    )
    waits = await load_dependencies(db, await _dependency_reader(request, db, visibility))
    return GithubWorkItemListResponse(
        items=[
            ListedGithubWorkItem(**dict(_work_item_response(
                item,
                scope,
                workspace_path,
                active_revision=authority_by_item[item.id].active_revision,
                pending_approval=authority_by_item[item.id].pending_approval,
                pending_revision=authority_by_item[item.id].pending_revision,
                continuation_revision_count=authority_by_item[item.id].revision_count,
                continuation_failed_head_count=authority_by_item[item.id].failed_head_count,
                display_state=authority_by_item[item.id].display_state,
            ).model_copy(update={
                "dispatch_nonce": None,
                "dispatch_head_ref": (
                    None if dispatch_ref_contains_private_binding(item.dispatch_head_ref, item.dispatch_nonce)
                    else item.dispatch_head_ref
                ),
            })), dependencies=waits.of_item(item))
            for item, scope, workspace_path, _total in rows
        ],
        total=rows[0].total if rows else 0,
    )


class RecoveryMerge(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    reason: str = Field(min_length=1, max_length=500)


async def _check_recovery_director(
    db: AsyncSession, request: Request, principal: Principal, preset_id: int,
) -> None:
    from app.api.v1.factory_maintenance import check_recovery_caller

    await check_recovery_caller(db, request, principal, preset_id)


@router.post("/presets/{preset_id}/work-items/{item_id}/recovery-merge")
async def recovery_merge_route(
    preset_id: int, item_id: int, request: RecoveryMerge, http_request: Request, response: Response,
    db: AsyncSession = Depends(get_db), write_context: dict = Depends(operator_write_context),
):
    from app.api.v1.factory_maintenance import context
    from app.services.github_accepted_delivery_service import RECOVERY_MERGE_DIRECTOR, RECOVERY_MERGE_SUPERVISOR
    from app.services.github_check_observation import GithubCheckObservationError
    from app.services.github_recovery_merge_service import recovery_merge

    response.headers["Cache-Control"] = "no-store"
    principal = route_principal(http_request)
    item, scope = await context(db, preset_id, item_id)
    policy = RECOVERY_MERGE_SUPERVISOR if principal.credential == "supervisor_pane" else RECOVERY_MERGE_DIRECTOR

    async def authority_check(session: AsyncSession) -> None:
        await _check_recovery_director(session, http_request, principal, preset_id)

    try:
        return await recovery_merge(
            db, item, scope, github_client, head=request.expected_head_sha, reason=request.reason,
            actor=_write_actor(write_context), policy=policy, authority_check=authority_check,
        )
    except GithubApprovalError as error:
        await db.rollback()
        raise HTTPException(status_code=error.status_code, detail=error.detail) from None
    except (TimeoutError, GithubClientResponseError, GithubCheckObservationError, httpx.HTTPError):
        await db.rollback()
        raise HTTPException(409, detail="accepted_delivery_evidence_unavailable") from None
    except (ValueError, IntegrityError, OperationalError):
        await db.rollback()
        raise HTTPException(409, detail="accepted_delivery_context_changed") from None


@router.post(
    "/github-work-items/{work_item_id}/retry",
    response_model=GithubWorkItemResponse,
)
async def retry_github_work_item(
    work_item_id: int,
    request: GithubWorkItemRetryRequest | None = None,
    principal: MailAgentSession | None = Depends(route_mail_session),
    db: AsyncSession = Depends(get_db),
    write_context: dict = Depends(operator_write_context),
):
    from app.services import factory_audit_service as audit

    item = await db.get(GithubWorkItem, work_item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="GitHub work item not found")
    scope = await db.get(TeamGithubScope, item.scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="GitHub scope not found")
    if principal is not None:
        slots = (
            await db.execute(
                select(AgentTeamSlot)
                .where(AgentTeamSlot.preset_id == scope.preset_id)
                .order_by(AgentTeamSlot.position, AgentTeamSlot.id)
            )
        ).scalars().all()
        preset = await db.get(AgentTeamPreset, scope.preset_id)
        leader = github_dispatch_service._leader_slot(
            list(slots), preset.leader_slot_id if preset is not None else None
        )
        leader_member = (
            await github_dispatch_service._slot_member(db, leader.id)
            if leader is not None
            else None
        )
        if (
            principal.source != "mcp"
            or principal.mailbox_status != "connected"
            or leader is None
            or leader_member is None
            or principal.team_slot_id != leader.id
            or principal.team_preset_id != scope.preset_id
            or principal.member_id != leader_member.id
            or leader_member.team_slot_id != leader.id
            or leader_member.team_preset_id != scope.preset_id
        ):
            raise HTTPException(status_code=403, detail="current_leader_required")
    authority = (await _load_work_item_authority(db, [item]))[item.id]
    eligibility = github_dispatch_service.retry_eligibility(
        item,
        pending_approval=authority.pending_approval is not None,
    )
    if not eligibility.allowed:
        raise _retry_conflict(item, eligibility.block_code or "retry_blocked")
    await github_dispatch_service.reset_for_retry(db, item)
    reason = request.reason if request is not None else None
    if reason:
        item.pending_reason = f"retry requested: {reason}"
    actor = _write_actor(write_context) if principal is None else audit.derive_actor(
        actor_kind="member", member_id=principal.member_id, session_id=principal.id, via="mail_tool",
    )
    await audit.record_event(
        db, event_kind="work_item_retry", source="agent_teams.retry_github_work_item",
        occurred_at=datetime.now(timezone.utc), actor=actor, item_id=item.id, action_outcome="applied",
        sanitized_reason=reason, before_values={"dispatch_status": "escalated"},
        after_values={"dispatch_status": item.dispatch_status},
    )
    await db.commit()
    return await _reload_work_item_response(db, item.id)


@router.post(
    "/presets/{preset_id}/work-items/{item_id}/resume-attempt",
    response_model=GithubWorkItemResponse,
)
async def resume_github_work_item_attempt(
    preset_id: int,
    item_id: int,
    request: GithubWorkItemResumeAttemptRequest,
    db: AsyncSession = Depends(get_db),
    write_context: dict | None = Depends(operator_write_context),
):
    try:
        await agent_team_service.require_preset_row(db, preset_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    item = await db.get(GithubWorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="GitHub work item not found")
    scope = await db.get(TeamGithubScope, item.scope_id)
    if scope is None or scope.preset_id != preset_id:
        raise HTTPException(status_code=404, detail="GitHub work item not found")
    slots = (
        await db.execute(
            select(AgentTeamSlot)
            .where(AgentTeamSlot.preset_id == preset_id)
            .order_by(AgentTeamSlot.position, AgentTeamSlot.id)
        )
    ).scalars().all()
    try:
        await github_dispatch_service.resume_prepared_attempt(
            db,
            item,
            scope,
            list(slots),
            reassign_to_slot_id=request.reassign_to_slot_id,
            actor=_write_actor(write_context),
        )
    except ResumeAttemptError as exc:
        await _observe_resume_rejection(db, item_id, exc.block_code, actor=_write_actor(write_context))
        raise _conflict(str(exc), exc.block_code) from exc
    return await _reload_work_item_response(db, item.id)


@router.post(
    "/github-work-items/{work_item_id}/abandon",
    response_model=GithubWorkItemResponse,
)
async def abandon_github_work_item(
    work_item_id: int,
    request: GithubWorkItemAbandonRequest | None = None,
    db: AsyncSession = Depends(get_db),
    write_context: dict | None = Depends(operator_write_context),
):
    item = await db.get(GithubWorkItem, work_item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="GitHub work item not found")
    scope = await db.get(TeamGithubScope, item.scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="GitHub scope not found")
    if item.dispatch_status not in {
        "ready_for_review",
        "awaiting_human_review",
        "dispatched",
        "verifying",
    }:
        # R07: an authenticated operator refusal is recorded with its item.
        refused_status = item.dispatch_status
        await _observe_refusal(
            db,
            event_kind="operator_escalation",
            source="agent_teams.abandon_github_work_item",
            actor=_write_actor(write_context),
            code="work_item_not_abandonable",
            scope_id=item.scope_id,
            item_id=item.id,
        )
        raise _conflict(
            f"Work item in status {refused_status} cannot be abandoned",
            block_code="work_item_not_abandonable",
        )
    note = (
        request.reason
        if request is not None and request.reason
        else (
            "Abandoned by operator; workspace lease will be reclaimed once the "
            "owner session is offline."
        )
    )
    # A06/A31/R07: the abandon action and its operator escalation fact commit
    # together, then the broadcast records its own notice result.
    # delivery_outcome stays null: an escalation is never a terminal delivery
    # outcome and later retries never inflate non-delivery counts.
    abandoned_item_id = item.id
    if not await github_dispatch_service.abandon_by_operator(
            db, item, note, actor=_write_actor(write_context)):
        present = await db.scalar(select(GithubWorkItem.dispatch_status).where(GithubWorkItem.id == abandoned_item_id))
        if present is None:
            raise HTTPException(status_code=404, detail="GitHub work item not found")
        raise HTTPException(status_code=409, detail={
            "message": f"The work item changed before it could be abandoned. It is now `{present}`. "
                       "Read it again, then decide.",
            "block_code": "work_item_context_changed", "dispatch_status": present})
    return await _reload_work_item_response(db, abandoned_item_id)


@router.post("/presets/{preset_id}/duplicate", response_model=AgentTeamPresetResponse)
async def duplicate_preset(
    preset_id: int,
    request: AgentTeamPresetUpdate,
    http_request: Request,
    db: AsyncSession = Depends(get_db),
):
    try:
        return await agent_team_service.duplicate_preset(
            db, preset_id, name=request.name, principal=route_principal(http_request),
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.post("/presets/{preset_id}/slots", response_model=AgentTeamPresetResponse)
async def add_slot(
    preset_id: int,
    request: AgentTeamSlotCreate,
    db: AsyncSession = Depends(get_db),
):
    try:
        return await agent_team_service.add_slot(db, preset_id, request)
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.patch("/slots/{slot_id}", response_model=AgentTeamPresetResponse)
async def update_slot(
    slot_id: int,
    request: AgentTeamSlotUpdate,
    db: AsyncSession = Depends(get_db),
):
    try:
        return await agent_team_service.update_slot(db, slot_id, request)
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.delete("/slots/{slot_id}", response_model=AgentTeamPresetResponse)
async def delete_slot(
    slot_id: int,
    db: AsyncSession = Depends(get_db),
):
    try:
        return await agent_team_service.delete_slot(db, slot_id)
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.post("/presets/{preset_id}/slots/reorder", response_model=AgentTeamPresetResponse)
async def reorder_slots(
    preset_id: int,
    request: AgentTeamSlotReorderRequest,
    db: AsyncSession = Depends(get_db),
):
    try:
        return await agent_team_service.reorder_slots(db, preset_id, request.slot_ids)
    except ValueError as exc:
        raise _bad_request(exc) from exc


def _require_safe_agent_launch(
    request: AgentTeamLaunchRequest | None,
    principal: MailAgentSession | None,
) -> None:
    if principal is None:
        return
    if principal.source != "mcp" or principal.mailbox_status != "connected":
        raise HTTPException(status_code=403, detail="authenticated_mcp_session_required")
    if request is not None and (
        request.slot_prompt_overrides is not None
        or request.repo_path_override is not None
        or request.include_disabled
        or not request.reuse_existing
        or request.adopt_unbound_sessions
        or request.skip_plan_confirmation
    ):
        raise HTTPException(
            status_code=403,
            detail={
                "message": "Launch overrides and forced respawn require an operator token",
                "block_code": "operator_launch_override_required",
            },
        )


class ReadinessAcknowledgementRequest(BaseModel):
    reason: str


@router.post("/github-scopes/{scope_id}/readiness-warnings/{code}/acknowledge")
async def acknowledge_readiness_warning(
    scope_id: int,
    code: str,
    request: ReadinessAcknowledgementRequest,
    http_request: Request,
    db: AsyncSession = Depends(get_db),
    write_context: dict | None = Depends(operator_write_context),
):
    """#2073 (IH-4b, plan H3): a Director acknowledges one readiness warning for this scope, with a reason.

    The acknowledgement holds for the check's current fingerprint and lapses when it changes. It is audited with the
    reason. Who may do this is the route-authority table's team_director rule.
    """
    from app.services import factory_audit_service as _audit
    from app.services.installation import acknowledgements as installation_acks
    from app.services.installation import readiness as installation_readiness
    from app.services.installation import runner as installation_runner
    from app.services.user_bootstrap import bootstrap_user_id

    reason = request.reason.strip()
    if not 1 <= len(reason) <= 500:
        raise HTTPException(status_code=422, detail={
            "code": "acknowledgement_reason_invalid", "message": "Give a reason of 1 to 500 characters."})
    if code not in installation_readiness.WARNING_CODES:
        raise HTTPException(status_code=422, detail={
            "code": "readiness_warning_unknown", "message": "This is not a readiness warning that can be acknowledged."})
    # V1 review 1057: the reason is validated as typed, then kept, returned and audited only after the audit's own
    # redaction, so a credential pasted into it is never stored or shown.
    reason = _audit.sanitize_reason(reason)
    scope = await db.get(TeamGithubScope, scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="GitHub scope not found")
    principal = route_principal(http_request)
    user_id = await bootstrap_user_id(db) if principal.is_bootstrap_operator else principal.user_id
    user = await db.get(FactoryUser, user_id) if user_id is not None else None
    if principal.credential == "emergency_key":
        label = installation_acks.EMERGENCY_KEY_LABEL
    else:
        label = (user.github_login or user.display_name) if user is not None else "a user who has since left"
    _state, results = installation_runner.installation_runner.cached_checks()
    result = installation_readiness.warning_result(scope.id, results, code)
    now = datetime.now(timezone.utc)
    row = InstallationAcknowledgement(
        scope_id=scope.id, code=code, fingerprint=installation_acks.current_fingerprint(result), reason=reason,
        evidence=dict(result.evidence) if result is not None else {}, actor_kind="operator",
        actor_credential=principal.credential, actor_label=label, actor_user_id=user_id,
        acknowledged_at=now.replace(tzinfo=None),
    )
    db.add(row)
    await _audit.record_event(
        db,
        event_kind="installation.warning_acknowledged",
        source="agent_teams.acknowledge_readiness_warning",
        occurred_at=now,
        actor=_write_actor(write_context),
        scope_id=scope.id,
        # The audit keeps allowlisted values only: the warning code as `kind`, the reason (sanitized) as the event's
        # reason, and the fingerprint in the correlation id.
        after_values={"kind": code, "status": "acknowledged"},
        sanitized_reason=reason,
        action_outcome="applied",
        correlation_id=f"installation_ack:{scope.id}:{code}:{row.fingerprint}",
    )
    await db.commit()
    return {"code": code, "acknowledged": True, "acknowledged_by": label,
            "acknowledged_at": now.isoformat(), "reason": reason}


@router.get("/github-scopes/{scope_id}/activation-readiness")
async def read_activation_readiness(
    scope_id: int,
    _operator: None = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    """Server-derived shared readiness for guided activation. Read-only.

    Pure and bounded: every identity-set query is capped before any hydration,
    fanout or native work. Native evidence is matched from recorded pane binding
    rows. No planner execution and no session synchronization run here. An
    incomplete observation blocks readiness and omits nothing silently.
    """
    return await evaluate_activation_readiness(scope_id, db)


async def evaluate_activation_readiness(scope_id: int, db: AsyncSession):
    from app.services.github_coordination_service import MCP_HEARTBEAT_TTL_SECONDS
    from app.services.installation.acknowledgements import load_acknowledgements
    from app.services.installation.readiness import cached_readiness

    scope = await db.get(TeamGithubScope, scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="GitHub scope not found")
    preset = await db.get(AgentTeamPreset, scope.preset_id)
    blockers: list[dict[str, object]] = []
    observed_at = datetime.now(timezone.utc).isoformat()

    # Bounded roster query first: nothing hydrates before this bound.
    slots = list((await db.scalars(
        select(AgentTeamSlot).where(AgentTeamSlot.preset_id == scope.preset_id)
        .order_by(AgentTeamSlot.position, AgentTeamSlot.id).limit(65)
    )).all())
    if len(slots) > 64:
        slots = slots[:64]
        blockers.append({"code": "readiness_context_limit",
                         "message": "The roster exceeds the bounded readiness observation."})
    # C2: one immutable authoritative selection snapshot, taken from the
    # roster query rows themselves. No later read may widen or replace it.
    selection_roster = tuple(
        (slot.id, slot.enabled, slot.provider) for slot in slots)
    enabled = [slot for slot in slots if slot.enabled]
    if any(blocker["code"] == "readiness_context_limit" for blocker in blockers):
        # B05: overflow stops member, session and native work entirely.
        return {
            "status": "blocked",
            "observed_at": observed_at,
            "blockers": blockers,
            **cached_readiness(scope_id, acknowledgements=await load_acknowledgements(db, scope_id)),
        }
    heartbeat_cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
        seconds=MCP_HEARTBEAT_TTL_SECONDS)

    async def binding_state(slot: AgentTeamSlot) -> tuple[bool, str | None, int | None, int | None, str | None]:
        """Current authenticated binding for one slot from bounded queries only."""
        # Select the latest member by slot first, then validate that member's
        # preset and kind. Prefiltering by preset or kind would skip the
        # newest invalid member and accept historical authority.
        candidates = list((await db.scalars(
            select(MailTeamMember).where(
                MailTeamMember.team_slot_id == slot.id,
            ).order_by(MailTeamMember.updated_at.desc(), MailTeamMember.id.desc()).limit(2)
        )).all())
        if not candidates:
            return False, "missing", None, None, None
        member = candidates[0]
        if member.team_preset_id != scope.preset_id:
            return False, "member_preset", member.id, None, None
        if member.participant_kind != "team_slot":
            return False, "member_kind", member.id, None, None
        sessions = list((await db.scalars(
            select(MailAgentSession).where(
                MailAgentSession.member_id == member.id,
                MailAgentSession.team_preset_id == scope.preset_id,
                MailAgentSession.team_slot_id == slot.id,
                MailAgentSession.source == "mcp",
                MailAgentSession.closed_at.is_(None),
                MailAgentSession.mailbox_status == "connected",
                MailAgentSession.capability_token_hash.is_not(None),
            ).order_by(MailAgentSession.id).limit(9)
            .execution_options(populate_existing=True)
        )).all())
        if len(sessions) > 8:
            return False, "context_limit", member.id, None, None
        qualifying = []
        skipped_dead = 0
        for session in sessions:
            if not session.wake_enabled:
                continue
            if session.provider != slot.provider:
                continue
            if session.last_seen_at is None or session.last_seen_at < heartbeat_cutoff:
                continue
            if session.bound_pane_pid is None or session.bound_pane_proc_start is None:
                continue
            # One strict liveness observation per candidate, reused by the lifetime check below.
            # A restart leaves the old pane's session `connected` until its heartbeat expires, and
            # its binding row is gone. A pane that is CONFIRMED dead (False) is skipped here, before
            # the binding lookup, so it cannot refuse the slot. Unknown (None) is never skipped:
            # it still refuses below. Two live candidates still refuse as ambiguous.
            from app.utils.peer_process import pane_agent_argv, pane_is_alive_strict
            pane_alive = pane_is_alive_strict(session.bound_pane_pid, session.bound_pane_proc_start)
            if pane_alive is False:
                skipped_dead += 1
                continue
            binding = (await db.scalars(
                select(AgentPaneBinding).where(
                    AgentPaneBinding.pane_pid == session.bound_pane_pid,
                    AgentPaneBinding.pane_proc_start == session.bound_pane_proc_start,
                    AgentPaneBinding.slot_id == slot.id,
                    AgentPaneBinding.preset_id == scope.preset_id,
                ).limit(2)
            )).first()
            if binding is None:
                return False, "native_mismatch", member.id, None, None
            # Multiple live pane bindings for one member are never resolved
            # silently: the qualifying list below refuses the ambiguity, which
            # also covers replaced or retired panes still bound in records.
            # Strict native identity: confirm the pane process start-time
            # lifetime before and after a bounded command read. One probe per
            # candidate, capped by the bounded session query.
            if pane_alive is not True:
                return False, "native_lifetime", member.id, None, None
            # Actual native provider/agent identity from the preserved
            # argument vector. argv[0] must be the registered executable;
            # supported argument positions are exact. Provider text anywhere
            # else, shell wrappers, arbitrary scripts and oversized commands
            # never confirm identity.
            omp_member = None
            if slot.provider == "omp-cli":
                from app.services.omp_activity_service import bound_omp_process
                omp_member = bound_omp_process(
                    session.bound_pane_pid, session.bound_pane_proc_start, slot.id,
                    (slot.launch_options or {}).get("session_id"), session.cwd,
                ) if session.cwd else None
                if omp_member is None or omp_member.pid != session.pid:
                    return False, "native_identity", member.id, None, None
            argv = (pane_agent_argv(omp_member.pid, omp_member.start) if omp_member
                    else pane_agent_argv(session.bound_pane_pid, session.bound_pane_proc_start))
            if argv is None:
                return False, "native_identity", member.id, None, None
            argv0 = argv[0].rsplit("/", 1)[-1]
            marker = {
                "claude-code": "claude",
                "codex-cli": "codex",
                "copilot-cli": "copilot",
                "opencode-cli": "opencode",
                "pi-cli": "pi",
            }.get(slot.provider, slot.provider)
            if argv0 in {"bash", "sh", "zsh", "fish", "dash", "ksh"}:
                return False, "native_identity", member.id, None, None
            if slot.provider in {"pi", "pi-cli"}:
                # Registered Pi recognizer semantics
                # (app/services/providers/pi_cli.py::_pi_command): the pi
                # executable, or node with the registered CLI script exactly
                # at argument position 1.
                import re as _re
                pi_identity = argv0 == "pi" or (
                    argv0 == "node" and len(argv) > 1
                    and bool(_re.search(r"/@earendil-works/pi-coding-agent/dist/bundle/cli\.js$", argv[1]))
                )
                if not pi_identity:
                    return False, "native_identity", member.id, None, None
            elif slot.provider == "muse-cli":
                # The muse launcher execs a versioned muse-bin-<version> binary
                # (app/services/providers/muse_cli.py::is_muse_command).
                from app.services.providers.muse_cli import is_muse_command
                if not is_muse_command(argv[0]):
                    return False, "native_identity", member.id, None, None
            elif slot.provider == "antigravity-cli":
                # The agy binary itself; the provider id is not an executable name
                # (app/services/providers/antigravity_cli.py::is_agy_executable).
                from app.services.providers.antigravity_cli import is_agy_executable
                if not is_agy_executable(argv[0]):
                    return False, "native_identity", member.id, None, None
            elif omp_member is None and not (argv0 == marker or argv0 == slot.provider):
                return False, "native_identity", member.id, None, None
            if slot.provider == "opencode-cli":
                # The exact v2 member for the slot's saved session, on OpenCode 2:
                # `opencode <dir> --standalone --session <id>`, never --continue
                # or the shared service (#731).
                from app.services import opencode_version
                from app.services.opencode_process_identity import parse_member_argv
                opencode_member = parse_member_argv(argv)
                if (opencode_member is None
                        or opencode_member.session_id != (slot.launch_options or {}).get("session_id")
                        or not opencode_version.member_gate_for_pane(
                            session.bound_pane_pid, session.bound_pane_proc_start).ready):
                    return False, "native_identity", member.id, None, None
            # Authenticated MCP process: when the session process differs
            # from the pane process it must not be confirmed dead. This is the
            # separate current process check, not connected or heartbeat
            # alone. The conservative wake-helper semantics are unchanged.
            from app.utils.peer_process import (
                pane_agent_argv,
                process_is_confirmed_dead,
                read_proc_stat,
            )
            if (session.pid != session.bound_pane_pid
                    and process_is_confirmed_dead(session.pid)):
                return False, "mcp_process", member.id, None, None
            # C3: bounded positive auxiliary MCP process and lifetime proof.
            # Missing, denied, malformed, oversized or reused process
            # identities refuse with a safe gap. Identity is tied to the
            # authenticated session and the current pane through the bounded
            # parent chain (at most four hops).
            observed_tick = None
            if session.pid != session.bound_pane_pid:
                # A2: tie the auxiliary process lifetime to its authenticated
                # registration evidence. A process that started after the
                # session registration is a post-registration reuse; an
                # uncertain clock identity refuses as well.
                from app.services.agent_activity_service import _process_started_at
                registered_at = session.created_at
                if registered_at is not None and registered_at.tzinfo is None:
                    registered_at = registered_at.replace(tzinfo=timezone.utc)
                first_stat = read_proc_stat(session.pid)
                if first_stat is None:
                    return False, "mcp_process_gap", member.id, None, None
                first_start = first_stat[1]
                observed_tick = first_start
                try:
                    started_at = _process_started_at(first_start)
                except (OSError, ValueError, TypeError, OverflowError):
                    return False, "mcp_process_gap", member.id, None, None
                if (registered_at is None
                        or registered_at > datetime.now(timezone.utc) + timedelta(seconds=5)
                        or started_at > registered_at):
                    return False, "mcp_process_gap", member.id, None, None
                current_pid = session.pid
                anchored = omp_member is not None and omp_member.start == first_start
                if omp_member is not None and not anchored:
                    return False, "mcp_process_gap", member.id, None, None
                for _hop in range(0 if anchored else 4):
                    stat = read_proc_stat(current_pid)
                    if stat is None or not isinstance(stat[1], str) or not stat[1]:
                        return False, "mcp_process_gap", member.id, None, None
                    ppid, start_time = stat
                    # Retain the first authenticated start tick through the
                    # leaf checks. A reused PID whose tick changed across the
                    # reads refuses; invalid ticks refuse as the safe gap.
                    if current_pid == session.pid and start_time != first_start:
                        return False, "mcp_process_gap", member.id, None, None
                    argv = pane_agent_argv(current_pid, start_time)
                    if argv is None:
                        # Oversized, malformed or identity changed across the
                        # bounded read window: refuse with the safe gap.
                        return False, "mcp_process_gap", member.id, None, None
                    # Reused or unknown identity: the auxiliary process must
                    # be the registered provider executable family, not
                    # another child that reused the PID. The current start
                    # tick alone cannot authenticate an older Mail session;
                    # the command identity is required alongside the
                    # authenticated session evidence.
                    aux_name = argv[0].rsplit("/", 1)[-1]
                    if aux_name in {"bash", "sh", "zsh", "fish", "dash", "ksh"}:
                        return False, "mcp_process_gap", member.id, None, None
                    if slot.provider in {"pi", "pi-cli"}:
                        import re as _re_aux
                        aux_identity = aux_name == "pi" or (
                            aux_name == "node" and len(argv) > 1
                            and bool(_re_aux.search(
                                r"/@earendil-works/pi-coding-agent/dist/bundle/cli\.js$", argv[1]))
                        )
                    elif slot.provider == "opencode-cli":
                        # Only the member's own private server, never the shared service.
                        from app.services.opencode_process_identity import is_private_server_argv
                        aux_identity = is_private_server_argv(argv)
                    else:
                        aux_identity = aux_name == marker or aux_name == slot.provider
                    if not aux_identity:
                        return False, "mcp_process_gap", member.id, None, None
                    if ppid == session.bound_pane_pid:
                        anchored = True
                        break
                    current_pid = ppid
                if not anchored:
                    return False, "mcp_process_gap", member.id, None, None
            # Actual lifecycle retirement: a retired pane lifecycle row means
            # the pane is retired. Newest binding order is not equivalent.
            from app.models.database import MailPaneLifecycle
            retired = (await db.scalars(
                select(MailPaneLifecycle.pane_pid).where(
                    MailPaneLifecycle.pane_pid == session.bound_pane_pid,
                    MailPaneLifecycle.pane_proc_start == session.bound_pane_proc_start,
                    MailPaneLifecycle.retired_at.is_not(None),
                ).limit(1)
            )).first()
            if retired is not None:
                return False, "native_retired", member.id, None, None
            qualifying.append(session)
        if len(qualifying) > 1:
            # Two or more simultaneously live bindings are never resolved
            # silently.
            return False, "ambiguous", member.id, None, None
        if not qualifying:
            # Every candidate was a confirmed dead pane: the lifetime refusal, not a stale heartbeat.
            return False, "native_lifetime" if skipped_dead else "stale", member.id, None, None
        return True, None, member.id, qualifying[0].id, observed_tick

    async def identity_signature(slot: AgentTeamSlot) -> tuple:
        """Fresh bounded immutable identity signature for one slot.

        Covers preset Leader assignment, roster slot state, current member
        identity and kind, complete session capability/wake/provider/freshness
        and pane lifetime fields, and pane binding rows with retirement order.
        """
        # Scalar-column rows and explicit fresh reads only: cached ORM
        # entities cannot hide changed identity fields from this comparison.
        slot_row = (await db.execute(select(
            AgentTeamSlot.enabled, AgentTeamSlot.provider,
        ).where(AgentTeamSlot.id == slot.id).limit(1))).first()
        preset_row = (await db.execute(select(
            AgentTeamPreset.leader_slot_id,
        ).where(AgentTeamPreset.id == scope.preset_id).limit(1))).first()
        member_row = (await db.execute(select(
            MailTeamMember.id, MailTeamMember.participant_kind, MailTeamMember.updated_at,
            MailTeamMember.team_preset_id,
        ).where(
            MailTeamMember.team_preset_id == scope.preset_id,
            MailTeamMember.team_slot_id == slot.id,
        ).order_by(MailTeamMember.updated_at.desc(), MailTeamMember.id.desc()).limit(1))).first()
        session_rows = list((await db.execute(select(
            MailAgentSession.id, MailAgentSession.member_id, MailAgentSession.pid,
            MailAgentSession.created_at,
            MailAgentSession.provider, MailAgentSession.wake_enabled,
            MailAgentSession.mailbox_status, MailAgentSession.capability_token_hash,
            MailAgentSession.last_seen_at, MailAgentSession.bound_pane_pid,
            MailAgentSession.bound_pane_proc_start,
        ).where(
            MailAgentSession.team_preset_id == scope.preset_id,
            MailAgentSession.team_slot_id == slot.id,
            MailAgentSession.closed_at.is_(None),
        ).order_by(MailAgentSession.id).limit(9))).all())
        binding_rows = list((await db.execute(select(
            AgentPaneBinding.id, AgentPaneBinding.pane_pid, AgentPaneBinding.pane_proc_start,
        ).where(
            AgentPaneBinding.slot_id == slot.id,
            AgentPaneBinding.preset_id == scope.preset_id,
        ).order_by(AgentPaneBinding.id.desc()).limit(3))).all())
        # The complete roster snapshot catches added enabled slots that
        # per-slot checks alone would miss.
        roster_rows = list((await db.execute(select(
            AgentTeamSlot.id, AgentTeamSlot.enabled, AgentTeamSlot.provider,
        ).where(AgentTeamSlot.preset_id == scope.preset_id)
          .order_by(AgentTeamSlot.position, AgentTeamSlot.id).limit(65))).all())
        return (
            slot_row if slot_row else None,
            preset_row[0] if preset_row else None,
            member_row if member_row else None,
            tuple(tuple(row) for row in session_rows),
            tuple(tuple(row) for row in binding_rows),
            tuple(tuple(row) for row in roster_rows),
        )

    # C-2: one complete immutable baseline is captured BEFORE any
    # validation. Validation runs against that baseline; a change between the
    # baseline and validation reads is refused, never absorbed.
    baselines: dict[int, tuple] = {}
    for slot in enabled[:64]:
        baselines[slot.id] = await identity_signature(slot)
        if baselines[slot.id][5] != selection_roster:
            blockers.append({"code": "binding_changed_during_observation",
                             "message": "The roster changed after the authoritative selection snapshot.",
                             "slot_ids": [slot.id]})
    states: dict[int, tuple[bool, str | None, int | None, int | None, str | None]] = {}
    signatures: dict[int, tuple] = {}
    for slot in enabled[:64]:
        states[slot.id] = await binding_state(slot)
        signatures[slot.id] = await identity_signature(slot)
        if signatures[slot.id] != baselines[slot.id]:
            blockers.append({"code": "binding_changed_during_observation",
                             "message": "The binding state changed between baseline and validation.",
                             "slot_ids": [slot.id]})

    leader = next((slot for slot in enabled if preset is not None and slot.id == preset.leader_slot_id), None)
    if leader is None:
        blockers.append({"code": "leader_assignment_missing",
                         "message": "An enabled explicit Leader assignment is required."})
    elif not states[leader.id][0]:
        blockers.append({"code": f"leader_binding_{states[leader.id][1]}",
                         "message": "The current authenticated Leader binding is not confirmed."})

    owner_slots = [slot for slot in enabled if leader is None or slot.id != leader.id]
    eligible_owner_slot_ids: set[int] = set()
    for slot in owner_slots[:64]:
        ok, reason, _bound_member_id, _bound_session_id, _bound_tick = states[slot.id]
        if ok:
            eligible_owner_slot_ids.add(slot.id)
        elif reason == "ambiguous":
            blockers.append({"code": "owner_binding_ambiguous",
                             "message": "One member has more than one live owner binding.",
                             "slot_ids": [slot.id]})
        elif reason != "missing":
            # A slot with no member is covered by the aggregate eligibility
            # blocker below; other gaps are named per slot.
            blockers.append({"code": f"owner_binding_{reason}",
                             "message": "An owner session binding is not current and authenticated.",
                             "slot_ids": [slot.id]})
    if not eligible_owner_slot_ids:
        blockers.append({"code": "owner_binding_missing",
                         "message": "A distinct eligible owner binding is required."})

    unbound_slots = [slot.display_name for slot in enabled[:64] if not states[slot.id][0]]
    if unbound_slots:
        blockers.append({"code": "provider_mail_not_ready",
                         "message": "Provider and Agent Mail readiness require existing authenticated sessions.",
                         "slot_names": sorted(set(unbound_slots))})

    # Post-observation revalidation: bindings must not change during the reads.
    # Gap 2: revalidate the complete current binding after the slow
    # observation: Leader assignment, roster membership and the current member.
    current_preset = await db.get(AgentTeamPreset, scope.preset_id)
    if (current_preset is not None and preset is not None
            and current_preset.leader_slot_id != preset.leader_slot_id):
        blockers.append({"code": "binding_changed_during_observation",
                         "message": "The Leader assignment changed during the observation."})
    for slot in enabled[:64]:
        # Fresh full re-evaluation: membership, session identity, wake state,
        # capability, provider, heartbeat freshness, pane identity, binding row
        # and native liveness must all still hold. The final complete snapshot
        # must equal both the post-validation signature and the immutable
        # baseline; scalar-column reads make it fresh, never cached.
        fresh_ok, _fresh_reason, fresh_member_id, fresh_session_id, fresh_tick = await binding_state(slot)
        fresh_signature = await identity_signature(slot)
        if (fresh_member_id != states[slot.id][2] or fresh_ok != states[slot.id][0]
                or fresh_session_id != states[slot.id][3]
                or fresh_tick != states[slot.id][4]
                or fresh_signature != signatures[slot.id]
                or fresh_signature != baselines[slot.id]
                or fresh_signature[5] != selection_roster):
            blockers.append({"code": "binding_changed_during_observation",
                             "message": "The complete binding state changed during the observation.",
                             "slot_ids": [slot.id]})

    return {
        "status": "blocked" if blockers else "ready",
        "observed_at": observed_at,
        "blockers": blockers,
        **cached_readiness(scope_id, acknowledgements=await load_acknowledgements(db, scope_id)),
    }


@router.post("/presets/{preset_id}/plan-launch", response_model=AgentTeamLaunchPlan)
async def plan_launch(
    preset_id: int,
    request: AgentTeamLaunchRequest | None = None,
    principal: MailAgentSession | None = Depends(route_mail_session),
    db: AsyncSession = Depends(get_db),
):
    _require_safe_agent_launch(request, principal)
    try:
        return await agent_team_service.plan_launch(db, preset_id, request)
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.post(
    "/presets/{preset_id}/launch/plan",
    response_model=AgentTeamLaunchPlan,
    include_in_schema=False,
)
async def plan_launch_compat(
    preset_id: int,
    request: AgentTeamLaunchRequest | None = None,
    principal: MailAgentSession | None = Depends(route_mail_session),
    db: AsyncSession = Depends(get_db),
):
    return await plan_launch(preset_id, request, principal, db)


@router.post("/presets/{preset_id}/launch", response_model=AgentTeamLaunchResult)
async def launch_preset(
    preset_id: int,
    request: AgentTeamLaunchRequest,
    db: AsyncSession = Depends(get_db),
):
    try:
        return await agent_team_service.launch(db, preset_id, request)
    except PlanConflictError as exc:
        # The plan check refuses before any launch row or session action. The
        # structured marker makes this a proven non-write for clients.
        detail: dict[str, object] = {
            "message": str(exc),
            "code": "plan_conflict",
            "proven_non_write": bool(exc.proven_non_write),
        }
        if exc.plan is not None:
            detail["plan"] = jsonable_encoder(exc.plan)
        raise HTTPException(status_code=409, detail=detail) from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.post('/github-work-items/{item_id}/scope-amendments', response_model=GithubContinuationRequestResponse)
async def request_github_scope_amendment(item_id: int, request: GithubScopeAmendmentCreate,
    session: MailAgentSession | None = Depends(mail_session), db: AsyncSession = Depends(get_db)):
    """Explicit entry point: clients cannot select the persisted authority origin."""
    return await request_github_work_item_continuation(item_id, request, session, db)


def _revision_review_response(fact):
    return GithubRevisionReviewResponse(**{key: getattr(fact, key)
        for key in GithubRevisionReviewResponse.model_fields})


@router.post('/github-work-items/{item_id}/revision-reviews', response_model=GithubRevisionReviewResponse)
async def record_github_revision_review(item_id: int, request: GithubRevisionReviewCreate,
    session: MailAgentSession | None = Depends(mail_session), db: AsyncSession = Depends(get_db)):
    from app.services.github_terminal_revision_service import record_revision_review
    if session is None:
        raise HTTPException(status_code=401, detail='session_token_required')
    require_session_slot(session)
    item = await db.get(GithubWorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail='work_item_not_found')
    try:
        fact = await record_revision_review(db, item, revision_number=request.revision,
            dispatch_nonce=request.dispatch_nonce, head_sha=request.head_sha,
            reviewer_member_id=session.member_id, verdict=request.verdict, summary=request.summary,
            evidence_url=request.evidence_url, actor=_session_actor(session),
            cause=request.cause, corrections=request.corrections)
        return _revision_review_response(fact)
    except GithubApprovalError as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


def _binding_unavailable():
    return HTTPException(status_code=409, detail='review_binding_unavailable')


def _not_reviewer():
    return HTTPException(status_code=403, detail='current_independent_reviewer_required')


async def _named_reviewer_binding(db, item, scope, member_id):
    """#999: the reviewer named on the watch for the PR's exact current head and the current policy, or refuse.

    Every check runs on fresh values, the current PR is read the way register() reads it, a failed read fails
    closed, and the authority is checked again after that remote await.
    """
    import re
    from app.models.database import GithubRequiredCheckWatch
    from app.services.factory_delivery_policy import effective_policy
    from app.services.github_approval_service import GithubApprovalError, github_approval_service
    from app.services.github_ci_watch_service import _digest, github_ci_watch_service as watches
    from app.services.github_head_acceptance_service import _fresh_item
    from app.services.github_terminal_revision_service import read_current_named_review_attempt
    fresh = await _fresh_item(db, item.id)
    named = fresh is not None and await db.scalar(select(GithubRequiredCheckWatch.id).where(
        GithubRequiredCheckWatch.work_item_id == item.id,
        GithubRequiredCheckWatch.dispatch_nonce == fresh.dispatch_nonce,
        GithubRequiredCheckWatch.scope_revision == fresh.active_scope_revision,
        GithubRequiredCheckWatch.reviewer_member_id == member_id).limit(1))
    if not named:
        raise _not_reviewer()  # not named for this attempt and revision: no remote read for a stranger
    capture = (github_approval_service.revision_review_attempt_context if fresh.active_scope_revision
               else github_approval_service.healthy_scope_context)
    try:
        context, owner, _leader, _workspace = await capture(db, item, scope)
        digest = _digest(effective_policy(item, scope))
    except GithubApprovalError:
        raise _binding_unavailable() from None
    def fence(values):
        # The PR's identity too (#1027 review): the item's branch and the scope's repository.
        return (values['dispatch_nonce'], values['active_scope_revision'], values['pr_number'],
                values['owner_slot_id'], values['team_id'], values['leader_slot_id'], values['dispatch_head_ref'],
                values['scope']['repo_owner'], values['scope']['repo_name'])
    before = fence(context)
    if context['pr_number'] is None:
        raise _binding_unavailable()
    try:
        pull = await watches._read_pull(scope, context['pr_number'])
    except Exception:
        raise _binding_unavailable() from None
    # After the remote await, the whole authority is read and fenced again (#1027 review): a current context,
    # the same attempt, revision, PR, owner, team, Leader, branch and repository, and the same effective policy.
    # Only these post-read values are used below, starting with the observed pull request.
    try:
        context, owner, _leader, _workspace = await capture(db, item, scope)
        digest_after = _digest(effective_policy(item, scope))
    except GithubApprovalError:
        raise _binding_unavailable() from None
    if fence(context) != before or digest_after != digest:
        raise _binding_unavailable()
    head = (pull.get('head') or {}) if isinstance(pull, dict) else {}
    sha = head.get('sha')
    if (not isinstance(pull, dict) or type(pull.get('number')) is not int or pull['number'] != context['pr_number']
            or pull.get('merged_at', True) is not None or pull.get('state') != 'open'
            or head.get('ref') != context['dispatch_head_ref']
            or (head.get('repo') or {}).get('full_name')
            != f"{context['scope']['repo_owner']}/{context['scope']['repo_name']}"
            or not isinstance(sha, str) or not re.fullmatch(r'[0-9a-f]{40}', sha)):
        raise _binding_unavailable()
    watch = await db.scalar(select(GithubRequiredCheckWatch).where(
        GithubRequiredCheckWatch.work_item_id == item.id,
        GithubRequiredCheckWatch.dispatch_nonce == context['dispatch_nonce'],
        GithubRequiredCheckWatch.scope_revision == context['active_scope_revision'],
        GithubRequiredCheckWatch.head_sha == sha).execution_options(populate_existing=True))
    member_slot = await db.scalar(select(MailTeamMember.team_slot_id).where(MailTeamMember.id == member_id))
    if (watch is None or watch.pr_number != context['pr_number'] or watch.owner_slot_id != context['owner_slot_id']
            or watch.reviewer_member_id != member_id or watch.policy_digest != digest_after
            or member_id == owner.id or member_slot is None or member_slot == context['leader_slot_id']):
        raise _not_reviewer()
    try:
        await watches._reviewer(db, context, member_id)
    except ValueError:
        raise _not_reviewer() from None
    try:
        bound = await read_current_named_review_attempt(db, context, watch, member_slot)
    except GithubApprovalError:
        raise _binding_unavailable() from None
    base = pull.get('base')
    return bound, (sha, base.get('sha') if isinstance(base, dict) else None)


@router.get('/github-work-items/{item_id}/review-binding', response_model=GithubReviewBindingResponse)
async def get_github_review_binding(item_id: int, session: MailAgentSession | None = Depends(mail_session),
    db: AsyncSession = Depends(get_db)):
    """Read the binding and any current first-plan comparison for an authorized reviewer.

    Allowed: the team's current verifier (the same rule as head reviews), or the reviewer named on the item's
    required-check watch for the PR's exact current head, revision and policy. Everyone else is refused. The
    nonce is private: it is returned to the reviewer only and must never be published.
    """
    from app.services.github_ci_watch_service import record_review_start
    from app.services.github_head_acceptance_service import current_reviewer, review_link_prefix
    from app.services.github_review_causes import blocking_reviews, effective_review_causes
    if session is None:
        raise HTTPException(status_code=401, detail='session_token_required')
    require_session_slot(session)
    item = await db.get(GithubWorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail='work_item_not_found')
    scope = await db.get(TeamGithubScope, item.scope_id)
    if scope is None:
        raise _binding_unavailable()
    observed_head_and_base = None
    if await current_reviewer(db, scope, item, session.member_id) == session.member_id:
        fresh = await db.get(GithubWorkItem, item_id, populate_existing=True)
    else:
        fresh, observed_head_and_base = await _named_reviewer_binding(db, item, scope, session.member_id)
    if fresh is None or fresh.scope_id != scope.id or fresh.pr_number is None or not fresh.dispatch_nonce:
        raise _binding_unavailable()
    comparison = work_item_path_comparison(fresh)
    if (comparison is not None and observed_head_and_base is not None
            and (comparison.head_sha, comparison.base_sha) != observed_head_and_base):
        comparison = None
    result = GithubReviewBindingResponse(work_item_id=item.id, pr_number=fresh.pr_number,
        dispatch_nonce=fresh.dispatch_nonce, active_scope_revision=fresh.active_scope_revision,
        review_link_prefix=review_link_prefix(scope, fresh.pr_number),
        initial_path_comparison=comparison, review_causes=effective_review_causes(scope),
        blocking_reviews=await blocking_reviews(db, fresh))
    head = observed_head_and_base[0] if observed_head_and_base is not None else fresh.verification_head_sha
    if head and fresh.launch_id is not None:
        try:
            await record_review_start(db, fresh, head, session.member_id, actor_member_id=session.member_id,
                                      source="agent_teams.get_github_review_binding", occurred_at=datetime.utcnow())
            await db.commit()
        except (IntegrityError, OperationalError):
            # Timing evidence can be missing without preventing a verifier from obtaining their binding.
            await db.rollback()
            logger.info("Review timing observation unavailable for work item %s", item_id)
    return result


@router.post('/github-work-items/{item_id}/head-reviews', response_model=GithubHeadReviewResponse)
async def record_github_head_review(item_id: int, request: GithubHeadReviewCreate,
    session: MailAgentSession | None = Depends(mail_session), db: AsyncSession = Depends(get_db)):
    """Record an explicit accepted or changes_required verdict for the PR's exact current head (#904)."""
    from app.services.github_head_acceptance_service import record_head_review
    if session is None:
        raise HTTPException(status_code=401, detail='session_token_required')
    require_session_slot(session)
    item = await db.get(GithubWorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail='work_item_not_found')
    try:
        fact = await record_head_review(db, item, dispatch_nonce=request.dispatch_nonce, head_sha=request.head_sha,
            reviewer_member_id=session.member_id, verdict=request.verdict, summary=request.summary,
            evidence_url=request.evidence_url, actor=_session_actor(session),
            cause=request.cause, corrections=request.corrections, review_kind=request.review_kind)
        return GithubHeadReviewResponse(**{key: getattr(fact, key) for key in GithubHeadReviewResponse.model_fields})
    except GithubApprovalError as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post('/github-work-items/{item_id}/revision-reviews/{review_id}/withdraw', response_model=GithubRevisionReviewResponse)
async def withdraw_github_revision_review(item_id: int, review_id: int, request: GithubRevisionReviewWithdraw,
    session: MailAgentSession | None = Depends(mail_session), db: AsyncSession = Depends(get_db)):
    from app.services.github_terminal_revision_service import withdraw_revision_review
    if session is None:
        raise HTTPException(status_code=401, detail='session_token_required')
    require_session_slot(session)
    item = await db.get(GithubWorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail='work_item_not_found')
    try:
        fact = await withdraw_revision_review(db, item, review_id=review_id,
            reviewer_member_id=session.member_id, dispatch_nonce=request.dispatch_nonce, actor=_session_actor(session))
        return _revision_review_response(fact)
    except GithubApprovalError as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post('/github-work-items/{item_id}/submitted-revision/settle-accepted', response_model=GithubScopeRevisionResponse)
async def settle_github_accepted_revision(item_id: int, request: GithubSubmittedRevisionEnd,
    session: MailAgentSession | None = Depends(mail_session), db: AsyncSession = Depends(get_db)):
    from app.services.github_terminal_revision_service import settle_accepted_revision
    if session is None:
        raise HTTPException(status_code=401, detail='session_token_required')
    require_session_slot(session)
    item = await db.get(GithubWorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail='work_item_not_found')
    try:
        revision = await settle_accepted_revision(db, item, review_id=request.review_id,
            leader_member_id=session.member_id, dispatch_nonce=request.dispatch_nonce,
            reason=request.reason, actor=_session_actor(session))
        return _scope_revision_response(revision)
    except GithubApprovalError as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


async def _leader_recovery(item_id, session, db, source, run):
    from sqlalchemy.exc import IntegrityError, InvalidRequestError, OperationalError
    from sqlalchemy.exc import MissingGreenlet
    """One Leader recovery: session identity from the authenticated row, refusals observed like the operator routes."""
    from app.services.github_leader_recovery_service import LeaderRecoveryError
    if session is None:
        raise HTTPException(status_code=401, detail='session_token_required')
    require_session_slot(session)
    item = await db.get(GithubWorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail='work_item_not_found')
    actor = _session_actor(session)  # plain values first: a rollback below expires the session row
    try:
        return await run(item)
    except LeaderRecoveryError as exc:
        await db.rollback()
        await _observe_refusal(db, event_kind='leader_recovery', source=source, actor=actor,
            code=exc.code, item_id=item_id)
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc
    except (IntegrityError, OperationalError, InvalidRequestError, MissingGreenlet) as exc:
        # A residual race (a lost claim, a locked row, an expired row) is a clean refusal; the caller repeats the
        # same request and the operation id makes it a replay.
        await db.rollback()
        await _observe_refusal(db, event_kind='leader_recovery', source=source, actor=actor,
            code='recovery_context_changed', item_id=item_id)
        raise HTTPException(status_code=409, detail='recovery_context_changed') from exc


async def _merged_pull_reader(db, item_id):
    from app.api.v1.factory_maintenance import read_merged_pull
    item = await db.get(GithubWorkItem, item_id)
    scope = await db.get(TeamGithubScope, item.scope_id)

    async def read():
        return await read_merged_pull(db, scope, item)
    return read


@router.post('/github-work-items/{item_id}/leader-recovery/cancel-revision')
async def leader_cancel_revision(item_id: int, request: CancelRevisionRequest,
    session: MailAgentSession | None = Depends(mail_session), db: AsyncSession = Depends(get_db)):
    from app.services import github_leader_recovery_service as recovery
    return await _leader_recovery(item_id, session, db, 'agent_teams.leader_cancel_revision',
        lambda item: recovery.cancel_revision(db, item, session, revision_number=request.revision_number,
            dispatch_nonce=request.dispatch_nonce, operation_id=request.operation_id, reason=request.reason))


@router.post('/github-work-items/{item_id}/leader-recovery/finalize-merged/preview')
async def leader_finalize_merged_preview(item_id: int,
    session: MailAgentSession | None = Depends(mail_session), db: AsyncSession = Depends(get_db)):
    from app.services import github_leader_recovery_service as recovery
    return await _leader_recovery(item_id, session, db, 'agent_teams.leader_finalize_merged_preview',
        lambda item: _with_reader(db, item_id, lambda read: recovery.finalize_preview(db, item, session, read_pull=read)))


@router.post('/github-work-items/{item_id}/leader-recovery/finalize-merged')
async def leader_finalize_merged(item_id: int, request: FinalizeMergedLeaderRequest,
    session: MailAgentSession | None = Depends(mail_session), db: AsyncSession = Depends(get_db)):
    from app.services import github_leader_recovery_service as recovery
    return await _leader_recovery(item_id, session, db, 'agent_teams.leader_finalize_merged',
        lambda item: _with_reader(db, item_id, lambda read: recovery.finalize_merged(db, item, session,
            read_pull=read, operation_id=request.operation_id,
            expected_context_sha256=request.expected_context_sha256, reason=request.reason)))


@router.get('/github-work-items/{item_id}/leader-recovery/release-workspace/context',
            response_model=WorkspaceReleaseContext)
async def leader_workspace_release_context(
    item_id: int,
    response: Response,
    session: MailAgentSession | None = Depends(mail_session),
    db: AsyncSession = Depends(get_db),
):
    from app.services import github_leader_recovery_service as recovery
    response.headers["Cache-Control"] = "no-store"
    return await _leader_recovery(item_id, session, db, 'agent_teams.leader_workspace_release_context',
        lambda item: recovery.release_workspace_context(db, item, session))


@router.post('/github-work-items/{item_id}/leader-recovery/release-workspace')
async def leader_release_workspace(item_id: int, request: ReleaseWorkspaceRequest,
    session: MailAgentSession | None = Depends(mail_session), db: AsyncSession = Depends(get_db)):
    from app.services import github_leader_recovery_service as recovery
    return await _leader_recovery(item_id, session, db, 'agent_teams.leader_release_workspace',
        lambda item: recovery.release_workspace(db, item, session, workspace_id=request.workspace_id,
            expected_leased_at=request.leased_at(), operation_id=request.operation_id, reason=request.reason))


@router.post('/github-work-items/{item_id}/leader-recovery/end-stopped')
async def leader_end_stopped(item_id: int, request: EndStoppedItemRequest,
    session: MailAgentSession | None = Depends(mail_session), db: AsyncSession = Depends(get_db)):
    from app.services import github_leader_recovery_service as recovery
    return await _leader_recovery(item_id, session, db, 'agent_teams.leader_end_stopped',
        lambda item: recovery.end_stopped(db, item, session, request))


async def _with_reader(db, item_id, call):
    return await call(await _merged_pull_reader(db, item_id))


@router.post('/github-work-items/{item_id}/submitted-revision/end', response_model=GithubScopeRevisionResponse)
async def end_github_submitted_revision(item_id: int, request: GithubSubmittedRevisionEnd,
    session: MailAgentSession | None = Depends(mail_session), db: AsyncSession = Depends(get_db)):
    from app.services.github_terminal_revision_service import end_submitted_revision
    if session is None:
        raise HTTPException(status_code=401, detail='session_token_required')
    require_session_slot(session)
    item = await db.get(GithubWorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail='work_item_not_found')
    try:
        revision = await end_submitted_revision(db, item, review_id=request.review_id,
            leader_member_id=session.member_id, dispatch_nonce=request.dispatch_nonce,
            reason=request.reason, actor=_session_actor(session))
        return _scope_revision_response(revision)
    except GithubApprovalError as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
