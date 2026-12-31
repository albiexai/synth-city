"""Recorded maintenance recovery requires operator authentication."""
import asyncio
from datetime import datetime, timezone
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import operator_audit_actor, operator_write_context, require_operator, route_principal
from app.api.v1.read_authority import ActorReadIdentity, require_user_or_legacy_operator
from app.database import get_db
from app.models.api_model import format_utc_time
from app.models.database import GithubAcceptedSourceImport, GithubMaintenanceEvent, GithubOwnerObservationPause, GithubWorkItem, TeamGithubScope, UserSession
from app.models.schemas import FinalizeMergedRequest, TerminalRevisionReconcileRequest
from app.services.github_terminal_revision_service import (
    finalize_merged_item, finalize_merged_preview, reconcile_terminal_revision, terminal_revision_report,
)
from app.services.accepted_source_imports import SourceImportRequest, register_source_import
from app.services.github_accepted_delivery_service import merge_accepted_delivery
from app.services.github_approval_service import GithubApprovalError
from app.services.github_client import GithubClientResponseError, github_client
from app.services.github_app_auth_service import GithubAppAuthError
from app.services.github_check_observation import GithubCheckObservationError
from app.services.github_end_stopped_item_service import EndStoppedItemRequest, end_stopped_item
from app.services.github_review_round_service import ReviewRoundDecision, decide as decide_review_rounds
from app.services.owner_observation_pause import resume_observation_pause
from app.services.maintenance_operations import digest
from app.services.principal import Principal
from app.services.supervisor_caller import resolve_supervisor_caller
from app.services.team_directors_service import serialize_policy_write
from app.services.user_sessions import USER_SESSION_HEADER, resolve_session_identity
from typing import Literal

router = APIRouter()


class ObservationResume(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    pause_id: int = Field(gt=0)
    reason: str = Field(min_length=1, max_length=240)


class AcceptedDeliveryMerge(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")


class IntegrationOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation_id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,100}$")
    expected_dispatch_nonce: str = Field(min_length=1, max_length=200)
    expected_scope_revision: int = Field(ge=0)
    expected_owner_slot: int = Field(gt=0)
    outcome: Literal["completed", "needs_coordination"]


async def context(db, preset_id, item_id):
    item = await db.get(GithubWorkItem, item_id)
    scope = await db.get(TeamGithubScope, item.scope_id) if item is not None else None
    if scope is None or scope.preset_id != preset_id:
        raise HTTPException(status_code=404, detail="Work item not found")
    return item, scope


async def check_recovery_caller(
    db: AsyncSession, request: Request, principal: Principal, preset_id: int,
    *, allow_admin_without_directorship: bool = False,
) -> None:
    from app.services.supervisor_ownership import is_active_admin, is_active_team_director

    if principal.credential == "supervisor_pane":
        caller = await resolve_supervisor_caller(request, db, fresh=True)
        if caller is None or (caller.actor_id, caller.owner_user_id) != (principal.supervisor_actor_id, principal.user_id):
            raise HTTPException(403, detail="supervisor_pane_not_bound")
        if not await is_active_admin(db, caller.owner_user_id):
            raise HTTPException(403, detail={"code": "admin_required"})
        if preset_id not in caller.teams:
            raise HTTPException(403, detail="supervisor_team_not_acting")
        return
    if principal.credential == "emergency_key":
        await require_operator(request.headers.get("x-synth-city-operator-token"))
        return
    # Per-session revocation takes the session row, independently of the team policy lock.
    await db.scalar(select(UserSession.id).where(UserSession.id == principal.session_id).with_for_update())
    token = request.headers.get(USER_SESSION_HEADER, "")
    identity = await resolve_session_identity(db, token, datetime.now(timezone.utc), touch=False)
    if identity is None:
        raise HTTPException(401, detail="user_session_invalid")
    user = identity.user
    await db.refresh(user, attribute_names=["role"])
    if (user.id, identity.session_id, user.role) != (principal.user_id, principal.session_id, principal.role):
        raise HTTPException(401, detail="user_session_invalid")
    if allow_admin_without_directorship and user.role == "admin":
        return
    if not await is_active_team_director(db, preset_id, user.id):
        raise HTTPException(403, detail={"code": "not_team_director"})


def _settlement_authority(db, http_request, preset_id, scope):
    """Check the caller's authority again inside the transaction that writes a decision or ends an item."""
    principal = route_principal(http_request)
    authorized = False

    async def check() -> None:
        nonlocal authorized
        if authorized:
            return  # The first fence holds these locks until the settlement commits.
        await serialize_policy_write(db)
        team_id = await db.scalar(select(TeamGithubScope.preset_id).where(TeamGithubScope.id == scope.id))
        if team_id != preset_id:
            raise ValueError("end_stopped_item_context_changed")
        await check_recovery_caller(db, http_request, principal, preset_id, allow_admin_without_directorship=True)
        authorized = True

    return check


@router.post("/presets/{preset_id}/work-items/{item_id}/end-stopped")
async def end_stopped_route(preset_id: int, item_id: int, request: EndStoppedItemRequest,
                            http_request: Request, response: Response, db: AsyncSession = Depends(get_db),
                            write_context: dict | None = Depends(operator_write_context)):
    response.headers["Cache-Control"] = "no-store"
    item, scope = await context(db, preset_id, item_id)
    settlement_authority = _settlement_authority(db, http_request, preset_id, scope)

    try:
        return await end_stopped_item(db, item, scope, request, actor=operator_audit_actor(write_context),
                                      before_commit=settlement_authority)
    except HTTPException:
        await db.rollback()
        raise
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except (IntegrityError, OperationalError):
        await db.rollback()
        raise HTTPException(status_code=409, detail="end_stopped_item_context_changed") from None


@router.post("/presets/{preset_id}/work-items/{item_id}/review-round-decision")
async def review_round_decision(preset_id: int, item_id: int, request: ReviewRoundDecision,
                                http_request: Request, response: Response, db: AsyncSession = Depends(get_db),
                                write_context: dict | None = Depends(operator_write_context)):
    response.headers["Cache-Control"] = "no-store"
    item, scope = await context(db, preset_id, item_id)
    # A caller without authority starts no GitHub read. No policy lock here: the decision takes it after the reads.
    await check_recovery_caller(
        db, http_request, route_principal(http_request), preset_id, allow_admin_without_directorship=True,
    )
    try:
        return await decide_review_rounds(
            db, item, scope, request, actor=operator_audit_actor(write_context),
            before_commit=_settlement_authority(db, http_request, preset_id, scope))
    except HTTPException:
        await db.rollback()
        raise
    except GithubApprovalError as error:
        await db.rollback()
        raise HTTPException(status_code=error.status_code, detail=error.args[0]) from None
    except ValueError as error:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(error)) from None
    except (GithubAppAuthError, httpx.HTTPError, GithubClientResponseError, IntegrityError, OperationalError):
        await db.rollback()
        raise HTTPException(status_code=409, detail="review_round_context_changed") from None


@router.get("/presets/{preset_id}/terminal-revisions")
async def terminal_revisions(preset_id: int, response: Response,
                             identity=Depends(require_user_or_legacy_operator), db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    report = await terminal_revision_report(db, preset_id)
    if isinstance(identity, ActorReadIdentity) or isinstance(identity, Principal) and identity.role == "member":
        for revision in report["revisions"]:
            revision.pop("context_sha256")
            revision["details_redacted"] = True
    return report


@router.post("/presets/{preset_id}/work-items/{item_id}/terminal-revisions/{revision_id}/reconcile")
async def terminal_revision_reconcile(preset_id: int, item_id: int, revision_id: int,
                                      request: TerminalRevisionReconcileRequest, response: Response,
                                      db: AsyncSession = Depends(get_db),
                                      write_context: dict | None = Depends(operator_write_context)):
    response.headers["Cache-Control"] = "no-store"
    item, _scope = await context(db, preset_id, item_id)
    try:
        return await reconcile_terminal_revision(db, item, revision_id, request.expected_context_sha256,
                                                 request.operation_id, request.reason,
                                                 actor=operator_audit_actor(write_context))
    except ValueError as error:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(error)) from None
    except (IntegrityError, OperationalError):
        await db.rollback()
        raise HTTPException(status_code=409, detail="terminal_revision_context_changed") from None


@router.post("/presets/{preset_id}/work-items/{item_id}/accepted-source-imports")
async def accepted_source_import(preset_id: int, item_id: int, request: SourceImportRequest,
                                response: Response,
                                db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    item, scope = await context(db, preset_id, item_id)
    try:
        async with asyncio.timeout(45):
            return await register_source_import(db, item, scope, request)
    except ValueError as error:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(error)) from None
    except (TimeoutError, GithubClientResponseError, GithubCheckObservationError, httpx.HTTPError):
        await db.rollback()
        raise HTTPException(status_code=409, detail="source_import_evidence_inconclusive") from None
    except (IntegrityError, OperationalError):
        await db.rollback()
        raise HTTPException(status_code=409, detail="source_import_context_changed") from None


@router.get("/presets/{preset_id}/work-items/{item_id}/accepted-source-imports")
async def accepted_source_imports(preset_id: int, item_id: int, response: Response,
                                 _operator=Depends(require_operator),
                                 db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    item, _scope = await context(db, preset_id, item_id)
    rows = (await db.scalars(select(GithubAcceptedSourceImport).where(
        GithubAcceptedSourceImport.work_item_id == item.id
    ).order_by(GithubAcceptedSourceImport.id.desc()).limit(65))).all()
    return {"work_item_id": item.id, "truncated": len(rows) > 64,
            "imports": [{"import_id": row.id, "operation_id": row.operation_id,
                         "scope_revision_id": row.scope_revision_id,
                         "accepted_repository": row.accepted_repository,
                         "accepted_pull_number": row.accepted_pull_number,
                         "accepted_source_sha": row.accepted_source_sha,
                         "accepted_merge_sha": row.accepted_merge_sha,
                         "observed_head_sha": row.observed_head_sha,
                         "paths": sorted(row.path_snapshots), "created_at": format_utc_time(row.created_at)}
                        for row in rows[:64]],
            "limits": "Exact accepted contents only. The original owner scope, baseline and budgets remain."}


@router.get("/presets/{preset_id}/work-items/{item_id}/observation-pauses")
async def observation_pauses(preset_id: int, item_id: int, response: Response,
                             _operator=Depends(require_operator), db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    item, _scope = await context(db, preset_id, item_id)
    records = (await db.scalars(select(GithubOwnerObservationPause).where(
        GithubOwnerObservationPause.work_item_id == item.id).order_by(GithubOwnerObservationPause.id.desc()).limit(20))).all()
    return {"work_item_id": item.id, "dispatch_status": item.dispatch_status,
            "pauses": [{"pause_id": row.id, "status": row.status, "wait_deadline": format_utc_time(row.deadline),
                        "paused_at": format_utc_time(row.paused_at) if row.paused_at is not None else None,
                        "resume_deadline": format_utc_time(row.resume_deadline) if row.resume_deadline is not None else None,
                        "resumed_at": format_utc_time(row.resumed_at) if row.resumed_at is not None else None,
                        "notice_status": row.notice_status} for row in records],
            "action": "Inspect the current owner and authority. Resume only the unchanged recorded observation pause.",
            "completion": "The resume operation returns resumed. The owner then reports actual progress within the existing nudge grace.",
            "limits": "No restart, new scope, ACK, retry, budget reset, merge or milestone acceptance."}


@router.post("/presets/{preset_id}/work-items/{item_id}/resume-observation")
async def resume_observation(preset_id: int, item_id: int, request: ObservationResume, response: Response,
                             db: AsyncSession = Depends(get_db),
                             write_context: dict | None = Depends(operator_write_context)):
    response.headers["Cache-Control"] = "no-store"
    item, scope = await context(db, preset_id, item_id)
    try:
        return await resume_observation_pause(db, item, scope, request.pause_id, request.reason,
                                              actor=operator_audit_actor(write_context))
    except ValueError as error:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(error)) from None
    except (IntegrityError, OperationalError):
        await db.rollback()
        raise HTTPException(status_code=409, detail="observation_resume_context_changed") from None


@router.post("/presets/{preset_id}/work-items/{item_id}/integration-outcome")
async def integration_outcome(preset_id: int, item_id: int, request: IntegrationOutcome, response: Response,
                             db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    item, _scope = await context(db,preset_id,item_id)
    identity=digest(request.model_dump())
    old=await db.scalar(select(GithubMaintenanceEvent).where(GithubMaintenanceEvent.operation_id==request.operation_id))
    if old:
        if old.work_item_id!=item_id or old.request_sha256!=identity:
            raise HTTPException(status_code=409,detail="maintenance_replay_conflict")
        return {"status":"already_recorded","outcome":old.outcome}
    try:
        claim=update(GithubWorkItem).where(
            GithubWorkItem.id==item_id,GithubWorkItem.dispatch_status=="dispatched",
            GithubWorkItem.dispatch_nonce==request.expected_dispatch_nonce,
            GithubWorkItem.active_scope_revision==request.expected_scope_revision,
            GithubWorkItem.owner_slot_id==request.expected_owner_slot,
        )
        if request.outcome=="needs_coordination":
            claim=claim.values(dispatch_status="escalated",escalation_reason="integration_update_conflict",
                recovery_escalated_at=datetime.now(timezone.utc).replace(tzinfo=None),
                status_note="The accepted integration update needs coordination. Preserve the owner, commits, conflicts, approval and finite budgets.")
        else:
            claim=claim.values(updated_at=GithubWorkItem.updated_at)
        claimed=await db.execute(claim.execution_options(synchronize_session=False))
        if claimed.rowcount!=1:
            await db.rollback()
            raise HTTPException(status_code=409,detail="maintenance_context_changed")
        db.add(GithubMaintenanceEvent(operation_id=request.operation_id,work_item_id=item_id,
                                     outcome=request.outcome,request_sha256=identity))
        await db.commit()
        return {"status":"recorded","outcome":request.outcome}
    except (IntegrityError,OperationalError):
        await db.rollback()
        raise HTTPException(status_code=409,detail="maintenance_context_changed") from None


async def read_merged_pull(db, scope, item):
    """Read the tracked PR fresh with the scope's own read access and verify it is this attempt's pull."""
    if item.pr_number is None:  # every caller turns this into a clean refusal, before a token or pull read
        raise ValueError("finalize_merged_pr_required")
    from app.services.github_approval_service import GithubApprovalError, github_approval_service
    from app.services.github_client import github_client
    from app.services.github_verification_service import github_verification_service as verification
    try:
        token = await github_approval_service.github_read_token(scope)
        pull = await github_client.get_pull(scope.repo_owner, scope.repo_name, int(item.pr_number), token=token)
        base = await verification.normalize_base_ref(scope, github_client, token=token, base_ref=item.dispatch_base_ref)
    except (GithubApprovalError, GithubClientResponseError, httpx.HTTPError):
        raise ValueError("finalize_merged_pr_unreadable") from None
    try:
        verification._verify_pull_identity(pull, scope, item, expected_base=base)
    except ValueError:
        raise ValueError("finalize_merged_pr_identity_invalid") from None
    return pull


@router.post("/presets/{preset_id}/work-items/{item_id}/finalize-merged")
async def finalize_merged_route(preset_id: int, item_id: int, request: FinalizeMergedRequest, response: Response,
                                db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    item, scope = await context(db, preset_id, item_id)
    try:
        if request.dry_run:  # fresh evidence and the digest only: no event, no settlement, no operation id used
            return await finalize_merged_preview(db, item, scope, lambda: read_merged_pull(db, scope, item))
        return await finalize_merged_item(db, item, scope, lambda: read_merged_pull(db, scope, item),
                                          expected_context_sha256=request.expected_context_sha256,
                                          operation_id=request.operation_id, reason=request.reason)
    except ValueError as error:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(error)) from None
    except (IntegrityError, OperationalError):
        await db.rollback()
        raise HTTPException(status_code=409, detail="finalize_merged_context_changed") from None


@router.post("/presets/{preset_id}/work-items/{item_id}/merge-accepted-delivery")
async def merge_accepted_delivery_route(preset_id: int, item_id: int, request: AcceptedDeliveryMerge,
                                        response: Response,
                                        db: AsyncSession = Depends(get_db),
                                        write_context: dict | None = Depends(operator_write_context)):
    response.headers["Cache-Control"] = "no-store"
    item, scope = await context(db, preset_id, item_id)
    try:
        async with asyncio.timeout(45):
            return await merge_accepted_delivery(db, item, scope, github_client,
                                                 head=request.expected_head_sha,
                                                 actor=operator_audit_actor(write_context))
    except GithubApprovalError as error:
        await db.rollback()
        raise HTTPException(status_code=error.status_code, detail=error.detail) from None
    except (TimeoutError, GithubClientResponseError, GithubCheckObservationError, httpx.HTTPError):
        await db.rollback()
        raise HTTPException(status_code=409, detail="accepted_delivery_evidence_unavailable") from None
    except (ValueError, IntegrityError, OperationalError):
        await db.rollback()
        raise HTTPException(status_code=409, detail="accepted_delivery_context_changed") from None
