"""External local Agent Mail orchestration endpoints."""
import logging
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import (
    enforce_director_access_path, operator_audit_actor, operator_write_context, require_operator,
    route_authority_identity, route_principal,
)
from app.api.v1.read_authority import require_user_or_legacy_operator
from app.database import get_db
from app.models.database import MailExternalActor
from app.models.schemas import (
    IssueDifficultyProvenance,
    IssueDifficultyWrite,
    ExternalAgentMailContextRequest,
    ExternalAgentMailHandoffRequest,
    ExternalAgentMailMessageRequest,
    ExternalAgentMailRequestStatus,
    ExternalAgentMailSendResponse,
    MailExternalActorCreate,
    MailExternalActorCreateResponse,
    MailExternalActorInventoryEntry,
    MailExternalActorResponse,
    MailThreadResponse,
    MailMessageResponse,
    TeamListResponse,
    SupervisorCheckinRequest,
    SupervisorReportObservation,
)
from app.services.agent_mail_service import ActorCredential, ActorSendScopeError
from app.services.external_agent_mail_service import (
    ExternalAgentMailAuthError,
    ExternalAgentMailCredentialError,
    ExternalAgentMailRateLimitError,
    ExternalThreadMissing,
    ExternalThreadUnavailable,
    external_agent_mail_service,
)
from app.services.factory_audit_service import AuditWriteError
from app.services import campaign_pace_service as pace
from app.services.campaign_pace_catalog import Submission
from app.services.mail_redaction import redact_lease_thread
from app.services.principal import Principal
from app.services.request_locality import is_local_request
from app.services.sqlite_busy_retry import SqliteBusyExhausted
from app.services.supervisor_caller import SESSION_HEADER, resolve_supervisor_caller
from app.services.supervisor_ownership import SupervisorOwnershipError, assign_owner, unowned_supervisors
from app.services.user_sessions import required_signin

from app.services.github_coordination_service import CoordinationError
from app.services.github_issue_difficulty_service import set_issue_difficulty

router = APIRouter()
ActorId = Annotated[int, Path(gt=0, le=2**63 - 1)]


def _bearer_token(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    prefix = "Bearer "
    if not authorization.startswith(prefix):
        return None
    token = authorization[len(prefix) :].strip()
    return token or None


def _is_loopback_request(request: Request) -> bool:
    host = request.client.host if request.client else ""
    return host in {"127.0.0.1", "::1", "localhost", "test", "testclient"}


async def external_actor(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> MailExternalActor:
    caller = await resolve_supervisor_caller(request, db)
    if caller is not None:
        actor = await db.scalar(select(MailExternalActor).where(
            MailExternalActor.id == caller.actor_id, MailExternalActor.revoked_at.is_(None),
            MailExternalActor.owner_user_id == caller.owner_user_id,
        ).execution_options(populate_existing=True))
        if actor is None:
            raise HTTPException(403, detail="supervisor_pane_not_bound")
        return actor

    try:
        return await external_agent_mail_service.authenticate_actor(
            db,
            _bearer_token(authorization),
            local=is_local_request(request),
        )
    except ExternalAgentMailAuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except SqliteBusyExhausted as exc:
        raise HTTPException(status_code=503, detail="external_actor_busy") from exc


def _rate_limit_response(exc: ExternalAgentMailRateLimitError) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail={
            "code": "external_agent_mail_rate_limited",
            "message": str(exc),
            "retry_after_seconds": exc.retry_after_seconds,
        },
        headers={"Retry-After": str(exc.retry_after_seconds)},
    )


def _send_refusal(exc: PermissionError) -> HTTPException:
    code = str(exc) if isinstance(exc, ActorSendScopeError) else "supervisor_actor_not_bound"
    return HTTPException(status_code=403, detail=code)


async def _change_actor_credential(
    db: AsyncSession, actor_id: int, action: Literal["revoke", "rotate", "restore"],
    write_context: dict, profile_request: MailExternalActorCreate | None = None,
):
    try:
        if action == "restore":
            # Finish any session touch before taking the browser policy lock.
            await db.commit()
        return await external_agent_mail_service.change_actor_credential(
            db, actor_id, action, operator_audit_actor(write_context), profile_request)
    except ExternalAgentMailCredentialError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except SqliteBusyExhausted as exc:
        raise HTTPException(status_code=503, detail="external_actor_busy") from exc
    except AuditWriteError as exc:
        raise HTTPException(status_code=503, detail="external_actor_audit_unavailable") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/actors", response_model=MailExternalActorCreateResponse)
async def create_external_actor(
    request: Request,
    actor_request: MailExternalActorCreate,
    response: Response,
    x_synth_city_operator_token: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
    write_context: dict = Depends(operator_write_context),
):
    """Provision a tab for the verified user, or register an outside tool: as a local admin, or with the operator key."""
    response.headers["Cache-Control"] = "no-store"
    try:
        principal = route_authority_identity(request)
        if isinstance(principal, Principal) and principal.credential == "session":
            # Provisioning acquires the policy lock before rechecking the session.
            # Finish any authentication write before entering that transaction.
            await db.commit()
            create = external_agent_mail_service.provision_browser_actor
            if required_signin():
                if not isinstance(actor_request.register_external, bool):
                    raise HTTPException(status_code=422, detail="register_external_must_be_boolean")
                if actor_request.register_external:
                    if not is_local_request(request):
                        raise HTTPException(status_code=403, detail="local_request_required")
                    create = external_agent_mail_service.register_owned_actor
            return await create(
                db, actor_request, principal.user_id, principal.session_id, operator_audit_actor(write_context),
            )
        if not _is_loopback_request(request):
            raise HTTPException(status_code=403, detail="External actor tokens can only be created locally")
        actor_id = await external_agent_mail_service.actor_id_for_key(db, actor_request.actor_key)
        if actor_id is not None:
            await enforce_director_access_path(db, write_context, operator_token=x_synth_city_operator_token,
                                               source="director_action.create_external_actor")
            await require_operator(x_synth_city_operator_token)
            return await _change_actor_credential(db, actor_id, "rotate", write_context, actor_request)
        return await external_agent_mail_service.create_actor(db, actor_request)
    except ExternalAgentMailCredentialError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except SqliteBusyExhausted as exc:
        raise HTTPException(status_code=503, detail="external_actor_busy") from exc
    except AuditWriteError as exc:
        raise HTTPException(status_code=503, detail="external_actor_audit_unavailable") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/actors/{actor_id}/revoke", response_model=MailExternalActorResponse)
async def revoke_external_actor(
    actor_id: ActorId, db: AsyncSession = Depends(get_db), write_context: dict = Depends(operator_write_context),
):
    return await _change_actor_credential(db, actor_id, "revoke", write_context)


@router.post("/actors/{actor_id}/rotate", response_model=MailExternalActorCreateResponse)
async def rotate_external_actor(
    actor_id: ActorId, response: Response, db: AsyncSession = Depends(get_db),
    write_context: dict = Depends(operator_write_context),
):
    response.headers["Cache-Control"] = "no-store"
    return await _change_actor_credential(db, actor_id, "rotate", write_context)


@router.post("/actors/{actor_id}/restore", response_model=MailExternalActorCreateResponse)
async def restore_external_actor(
    actor_id: ActorId, response: Response, db: AsyncSession = Depends(get_db),
    write_context: dict = Depends(operator_write_context),
):
    response.headers["Cache-Control"] = "no-store"
    return await _change_actor_credential(db, actor_id, "restore", write_context)


class SupervisorOwnerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: int = Field(gt=0, le=2**63 - 1, strict=True)


@router.put("/actors/{actor_id}/owner", status_code=204)
async def assign_supervisor_owner(
    actor_id: ActorId, payload: SupervisorOwnerRequest, request: Request, db: AsyncSession = Depends(get_db),
):
    principal = route_principal(request)
    if principal.credential == "session":
        # Release the session touch before assign_owner takes the user-policy lock.
        await db.commit()
    try:
        await assign_owner(db, actor_id, payload.user_id, principal=principal)
    except SupervisorOwnershipError as exc:
        detail = {"code": exc.code} if exc.code == "admin_required" else exc.code
        raise HTTPException(status_code=exc.status, detail=detail) from exc


async def _actor_inventory(db, *filters):
    fields = MailExternalActor
    rows = await db.execute(select(
        fields.id, fields.actor_key, fields.display_name, fields.kind,
        fields.created_at, fields.last_used_at, fields.revoked_at,
    ).where(*filters).order_by(fields.actor_key))
    return [MailExternalActorInventoryEntry.model_validate(row) for row in rows.mappings()]


@router.get("/actors", response_model=list[MailExternalActorInventoryEntry],
            dependencies=[Depends(require_operator)])
async def list_external_actors(response: Response, db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return await _actor_inventory(db)


@router.get("/actors/unowned-supervisors", response_model=list[MailExternalActorInventoryEntry],
            dependencies=[Depends(require_user_or_legacy_operator)])
async def list_unowned_supervisors(response: Response, db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return await _actor_inventory(db, unowned_supervisors())


@router.get("/actors/me", response_model=MailExternalActorResponse)
async def get_external_actor_me(actor: MailExternalActor = Depends(external_actor)):
    return external_agent_mail_service.actor_response(actor)


async def _checkin_credential(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> MailExternalActor | str:
    """Authenticate untagged Mail reports before FastAPI validates the report fields."""
    from app.services.supervisor_runner.store import digest

    try:
        payload = await request.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict) or payload.get("run_id") is None:
        return await external_actor(request, authorization, db)
    if SESSION_HEADER in request.headers:
        await resolve_supervisor_caller(request, db)
        raise HTTPException(403, detail="managed_report_refused")

    token = _bearer_token(authorization)
    if not token:
        logging.getLogger(__name__).warning("managed_report_denied: missing credential")
        raise HTTPException(status_code=401, detail="report_credential_required")
    return digest(token)


@router.post("/supervisor-checkin", response_model=SupervisorReportObservation)
async def checkin_supervisor(
    http_request: Request,
    request: SupervisorCheckinRequest,
    credential: MailExternalActor | str = Depends(_checkin_credential),
    db: AsyncSession = Depends(get_db),
):
    from app.services.agent_team_supervisor_service import supervisor_checkin
    from app.services.supervisor_runner.store import report_authority

    managed = None
    if isinstance(credential, MailExternalActor):
        actor = credential
    else:
        managed = (request.run_id, credential)
        actor_id = await db.scalar(report_authority(*managed, request.preset_id))
        if actor_id is None:
            logging.getLogger(__name__).warning("managed_report_denied: authority mismatch")
            raise HTTPException(status_code=403, detail="managed_report_refused")
        actor = await db.get(MailExternalActor, actor_id)
        if actor is None:
            raise HTTPException(status_code=403, detail="managed_report_refused")
    try:
        return await supervisor_checkin(
            db, actor, request.preset_id, request.next_check_at, request.note, managed=managed,
            via="pane" if getattr(http_request.state, "supervisor_caller", None) is not None else "token",
        )
    except PermissionError as exc:
        if managed:
            logging.getLogger(__name__).warning("managed_report_denied: binding changed before write")
        raise HTTPException(status_code=403, detail="supervisor_actor_not_bound") from exc
    except ValueError as exc:
        code = str(exc)
        raise HTTPException(status_code=409 if code == "supervisor_binding_changed" else 400,
                            detail=code) from exc


@router.get("/members", response_model=TeamListResponse)
async def list_external_agent_mail_members(
    actor: MailExternalActor = Depends(external_actor),
    db: AsyncSession = Depends(get_db),
):
    return await external_agent_mail_service.list_members(db, actor_id=actor.id)


@router.post("/messages", response_model=ExternalAgentMailSendResponse)
async def send_external_agent_mail_message(
    request: ExternalAgentMailMessageRequest,
    actor: MailExternalActor = Depends(external_actor),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await external_agent_mail_service.send_direct_message(db, actor, request)
    except PermissionError as exc:
        raise _send_refusal(exc) from exc
    except ExternalAgentMailRateLimitError as exc:
        raise _rate_limit_response(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/supervisor-inbox", response_model=list[MailMessageResponse])
async def read_supervisor_inbox(limit: int = 50, actor: MailExternalActor = Depends(external_actor),
                                db: AsyncSession = Depends(get_db)):
    from app.services.agent_team_supervisor_service import supervisor_inbox
    from app.services.mail_redaction import redact_lease_message
    try:
        return [redact_lease_message(message) for message in await supervisor_inbox(db, actor, limit=limit)]
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="supervisor_actor_not_bound") from exc


@router.post("/campaign-summaries/{request_id}")
async def submit_supervisor_campaign_pace(
    request_id: Annotated[int, Path(gt=0, lt=2**63)], request: Submission,
    actor: MailExternalActor = Depends(external_actor), db: AsyncSession = Depends(get_db),
):
    try:
        return await pace.submit(db, request_id, request, actor_id=actor.id, credential=ActorCredential.of(actor))
    except pace.PaceError as error:
        await db.rollback()
        raise HTTPException(error.status, error.detail()) from None


@router.post("/broadcasts", response_model=ExternalAgentMailSendResponse)
async def send_external_agent_mail_broadcast(
    http_request: Request,
    request: ExternalAgentMailMessageRequest,
    actor: MailExternalActor = Depends(external_actor),
    db: AsyncSession = Depends(get_db),
):
    if SESSION_HEADER in http_request.headers:
        raise HTTPException(403, detail="supervisor_route_not_allowed")
    if request.audience_type == "operator_global":
        raise HTTPException(status_code=403, detail="operator_global_forbidden")
    if request.audience_type not in {"team_preset", "repository", "work_item"}:
        raise HTTPException(status_code=400, detail="broadcast_audience_required")
    if request.audience_id is None:
        raise HTTPException(status_code=400, detail="broadcast_audience_id_required")
    if request.recipient_member_id is not None:
        raise HTTPException(status_code=400, detail="broadcast_recipient_not_allowed")
    try:
        return await external_agent_mail_service.send_broadcast(db, actor, request)
    except PermissionError as exc:
        raise _send_refusal(exc) from exc
    except ExternalAgentMailRateLimitError as exc:
        raise _rate_limit_response(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/context-requests", response_model=ExternalAgentMailSendResponse)
async def send_external_agent_mail_context_request(
    request: ExternalAgentMailContextRequest,
    actor: MailExternalActor = Depends(external_actor),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await external_agent_mail_service.send_context_request(db, actor, request)
    except PermissionError as exc:
        raise _send_refusal(exc) from exc
    except ExternalAgentMailRateLimitError as exc:
        raise _rate_limit_response(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/handoffs", response_model=ExternalAgentMailSendResponse)
async def send_external_agent_mail_handoff(
    request: ExternalAgentMailHandoffRequest,
    actor: MailExternalActor = Depends(external_actor),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await external_agent_mail_service.send_handoff(db, actor, request)
    except PermissionError as exc:
        raise _send_refusal(exc) from exc
    except ExternalAgentMailRateLimitError as exc:
        raise _rate_limit_response(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/threads/{message_id}/replies", response_model=ExternalAgentMailSendResponse)
async def reply_external_agent_mail_thread(
    message_id: int,
    request: ExternalAgentMailMessageRequest,
    actor: MailExternalActor = Depends(external_actor),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await external_agent_mail_service.reply_in_thread(db, actor, message_id, request)
    except (ExternalThreadMissing, ExternalThreadUnavailable) as exc:
        raise HTTPException(status_code=404, detail="thread_not_found") from exc
    except PermissionError as exc:
        raise _send_refusal(exc) from exc
    except ExternalAgentMailRateLimitError as exc:
        raise _rate_limit_response(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/work-items/{work_item_id}/difficulty", response_model=IssueDifficultyProvenance)
async def set_supervisor_issue_difficulty(
    work_item_id: int,
    request: IssueDifficultyWrite,
    actor: MailExternalActor = Depends(external_actor),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await set_issue_difficulty(db, work_item_id, request.difficulty, source="supervisor", external_actor=actor)
    except CoordinationError as exc:
        raise HTTPException(exc.status, detail=exc.code) from exc


@router.get("/threads/{message_id}", response_model=MailThreadResponse)
async def get_external_agent_mail_thread(
    message_id: int,
    actor: MailExternalActor = Depends(external_actor),
    db: AsyncSession = Depends(get_db),
):
    try:
        return redact_lease_thread(
            await external_agent_mail_service.thread(db, actor, message_id)
        )
    except (PermissionError, ValueError) as exc:
        # A refusal must not reveal whether the message exists.
        raise HTTPException(status_code=404, detail="thread_not_found") from exc


@router.get("/requests/{message_id}/status", response_model=ExternalAgentMailRequestStatus)
async def get_external_agent_mail_request_status(
    message_id: int,
    actor: MailExternalActor = Depends(external_actor),
    db: AsyncSession = Depends(get_db),
):
    try:
        return redact_lease_thread(await external_agent_mail_service.request_status(db, actor, message_id))
    except (ExternalThreadMissing, ExternalThreadUnavailable) as exc:
        raise HTTPException(status_code=404, detail="thread_not_found") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/requests/{message_id}/wait", response_model=ExternalAgentMailRequestStatus)
async def wait_external_agent_mail_request_status(
    message_id: int,
    timeout_seconds: int = 30,
    actor: MailExternalActor = Depends(external_actor),
    db: AsyncSession = Depends(get_db),
):
    try:
        return redact_lease_thread(await external_agent_mail_service.wait_for_request_status(
            db,
            actor,
            message_id,
            timeout_seconds,
        ))
    except (ExternalThreadMissing, ExternalThreadUnavailable) as exc:
        raise HTTPException(status_code=404, detail="thread_not_found") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/requests/{message_id}/ack", response_model=ExternalAgentMailRequestStatus)
async def ack_external_agent_mail_request(
    message_id: int,
    response: Response,
    actor: MailExternalActor = Depends(external_actor),
    db: AsyncSession = Depends(get_db),
):
    try:
        response.status_code = 200
        return redact_lease_thread(await external_agent_mail_service.acknowledge_external_request(db, actor, message_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/requests/{message_id}/actor-ack",
    response_model=ExternalAgentMailRequestStatus,
)
async def actor_ack_external_agent_mail_request(
    message_id: int,
    actor: MailExternalActor = Depends(external_actor),
    db: AsyncSession = Depends(get_db),
):
    """Acknowledge an actor-owned or addressed request."""
    try:
        return redact_lease_thread(await external_agent_mail_service.acknowledge_actor_request(
            db, actor, message_id
        ))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
