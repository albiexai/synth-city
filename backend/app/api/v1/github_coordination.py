"""Operator configuration, safe observation, and current-Leader assessments."""
import asyncio
from fastapi import APIRouter, Depends, HTTPException, Request, Response
import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import (
    factory_read_visibility, operator_audit_actor, operator_write_context,
    require_mail_session, route_mail_session,
)
from app.api.v1.factory import _dependency_reader
from app.api.v1.read_authority import ReadIdentity, require_agent_or_user
from app.database import get_db
from app.models.coordination import CoordinationAssessment, CoordinationPolicy, OperatorActionContextPreparation, OwnerFollowupRequest
from app.models.database import MailAgentSession
from app.models.schemas import (
    ClearWorkItemDispositionRequest, WorkItemDispositionCleared, WorkItemDispositionRequest, WorkItemDispositionResult,
)
from app.services.factory_audit_service import derive_actor
from app.services.github_coordination_service import CoordinationError, github_coordination_service as service
from app.services.github_operator_attention_service import github_operator_attention_service
from app.services.shared_read_cache import shared_read_cache

router = APIRouter()


@router.post("/github-scopes/{scope_id}/owner-followups")
async def owner_followup(
    scope_id: int, request: OwnerFollowupRequest, response: Response,
    principal: MailAgentSession = Depends(require_mail_session), db: AsyncSession = Depends(get_db),
):
    from app.services.github_owner_followup_service import github_owner_followup_service
    response.headers["Cache-Control"] = "no-store"
    try:
        return await asyncio.wait_for(github_owner_followup_service.report(
            db, scope_id, principal, request), timeout=9)
    except CoordinationError as error:
        raise conflict(error) from error
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="followup_read_changed") from None
    except (TimeoutError, OSError):
        raise HTTPException(status_code=409, detail="followup_observation_unknown") from None


@router.put("/github-scopes/{scope_id}/work-items/{work_item_id}/disposition",
            response_model=WorkItemDispositionResult)
async def work_item_disposition(
    scope_id: int, work_item_id: int, request: WorkItemDispositionRequest,
    principal: MailAgentSession | None = Depends(route_mail_session),
    write_context: dict = Depends(operator_write_context),
    db: AsyncSession = Depends(get_db),
):
    from app.services.github_work_item_disposition_service import record_disposition

    try:
        actor = await _disposition_actor(db, scope_id, principal, write_context)
        return await record_disposition(db, scope_id=scope_id, work_item_id=work_item_id, request=request, actor=actor)
    except CoordinationError as error:
        await db.rollback()
        raise conflict(error) from error


@router.delete("/github-scopes/{scope_id}/work-items/{work_item_id}/disposition",
               response_model=WorkItemDispositionCleared)
async def clear_work_item_disposition(
    scope_id: int, work_item_id: int, request: ClearWorkItemDispositionRequest,
    principal: MailAgentSession | None = Depends(route_mail_session),
    write_context: dict = Depends(operator_write_context),
    db: AsyncSession = Depends(get_db),
):
    from app.services.github_work_item_disposition_service import clear_disposition

    try:
        actor = await _disposition_actor(db, scope_id, principal, write_context)
        return await clear_disposition(
            db, scope_id=scope_id, work_item_id=work_item_id, reason=request.reason, actor=actor)
    except CoordinationError as error:
        await db.rollback()
        raise conflict(error) from error


async def _disposition_actor(
    db: AsyncSession, scope_id: int, principal: MailAgentSession | None, write_context: dict,
) -> dict:
    """An agent must be the current Leader of the scope. The route rule has checked everybody else."""
    if principal is None:
        return operator_audit_actor(write_context)
    leader = await service.require_leader(db, scope_id, principal)
    return derive_actor(actor_kind="member", member_id=leader.member_id, session_id=leader.id, via="mail_tool")


def conflict(error: CoordinationError):
    detail = {"code": error.code, "message": error.message} if error.message else error.code
    return HTTPException(status_code=error.status, detail=detail)


@router.get("/presets/{preset_id}/human-actions")
async def human_actions(preset_id: int, request: Request, response: Response, include_templates: bool = False,
                        db: AsyncSession = Depends(get_db), visibility: tuple = Depends(factory_read_visibility)):
    response.headers["Cache-Control"] = "no-store"

    async def load():
        try:
            return await asyncio.wait_for(github_operator_attention_service.summary(
                db, preset_id, include_templates=include_templates), timeout=9)
        except CoordinationError as error:
            raise conflict(error) from error
        except TimeoutError:
            raise HTTPException(status_code=409, detail="human_action_observations_unavailable") from None

    if include_templates:
        # Decision gates need a new observation, even if an equivalent read is already running.
        return await load()
    return await shared_read_cache.response(
        database=db.get_bind(), visibility=visibility, query=("human-actions", preset_id), load=load,
        condition=",".join(request.headers.getlist("if-none-match")), cache_control="no-store",
        remote_address=request.client.host if request.client else "",
    )


@router.post("/github-scopes/{scope_id}/operator-action-contexts/prepare")
async def prepare_operator_action_contexts(
    scope_id: int, request: OperatorActionContextPreparation, response: Response,
    principal: MailAgentSession = Depends(require_mail_session), db: AsyncSession = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    try:
        return await asyncio.wait_for(service.prepare_operator_contexts(
            db, scope_id, principal, request.entries), timeout=9)
    except CoordinationError as error:
        raise conflict(error) from error
    except (TimeoutError, OSError, httpx.HTTPError):
        raise HTTPException(status_code=409, detail="human_action_context_unavailable") from None


@router.get("/github-scopes/{scope_id}/coordination")
async def coordination_summary(scope_id: int, response: Response, db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    try:
        return await service.summary(db, scope_id)
    except CoordinationError as error:
        raise conflict(error) from error


@router.put("/github-scopes/{scope_id}/coordination-policy")
async def coordination_policy(scope_id: int, request: CoordinationPolicy, db: AsyncSession = Depends(get_db)):
    try:
        await service.configure(db, scope_id, request)
        return await service.summary(db, scope_id)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="coordination_policy_changed")
    except CoordinationError as error:
        raise conflict(error) from error


@router.get("/github-scopes/{scope_id}/coordination-request")
async def coordination_request(
    scope_id: int, request: Request, response: Response,
    caller: ReadIdentity | None = Depends(require_agent_or_user),
    db: AsyncSession = Depends(get_db), visibility: tuple = Depends(factory_read_visibility),
):
    response.headers["Cache-Control"] = "no-store"
    principal = caller if isinstance(caller, MailAgentSession) else None  # only an agent can get a token
    try:
        if principal is not None:
            await service.require_leader(db, scope_id, principal)
        result = await service.request(db, scope_id, principal=principal)
        reader = await _dependency_reader(request, db, visibility)
        result["observations"] = await service.with_dependencies(db, scope_id, result["observations"], reader)
        return result
    except CoordinationError as error:
        raise conflict(error) from error


@router.post("/github-scopes/{scope_id}/coordination-assessments")
async def coordination_assessment(
    scope_id: int, request: CoordinationAssessment,
    principal: MailAgentSession = Depends(require_mail_session),
    db: AsyncSession = Depends(get_db),
):
    try:
        await service.assess(db, scope_id, principal, request)
        return await service.summary(db, scope_id)
    except CoordinationError as error:
        raise conflict(error) from error
    except (TimeoutError, OSError, httpx.HTTPError):
        raise HTTPException(status_code=409, detail="backlog_unavailable")
