"""Agent Mail endpoints: team roster, messages, agent registration, hooks, install."""
import asyncio
import hmac
import logging
import os
import sqlite3
from datetime import datetime
from typing import Annotated, Any, Literal, Optional

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import (
    close_mail_session,
    mail_session,
    require_current_mail_session,
    require_mail_session,
    require_operator,
    route_authority_identity,
    resolve_request_pane,
    resolve_request_pane_detailed,
)
from app.api.v1.read_authority import read_identity, read_team_scope
from app.config import settings
from app.database import get_db
from app.models.api_model import format_utc_time
from app.utils import peer_process
from mcp_shim.team_question_hook import is_guarded_tool
from app.services import request_preflight
from app.models.database import (
    AgentTeamSlot,
    GithubApprovalRequest,
    GithubWorkItem,
    GithubWorkspace,
    MailAgentSession,
    MailPaneLifecycle,
    MailMessage,
    MailTeamMember,
    MailWakeAttempt,
    TeamGithubScope,
)
from app.models.schemas import (
    IssueDifficultyProvenance,
    IssueDifficultyWrite,
    AgentMailInstallStatus,
    AgentMailSnippets,
    GithubApprovalRequestResponse,
    MailAgentRegisterRequest,
    MailAgentRegisterResponse,
    MailApprovalRequestCreate,
    MailRequiredCheckWatchCreate,
    MailContinuationDecisionRequest,
    MailInboxResponse,
    MailDecisionRequest,
    MailMemberResponse,
    MailMemberUpdate,
    MailMessageCreate,
    MailMessageResponse,
    SupervisorMessageRequest,
    MailThreadResponse,
    TeamListResponse,
)
from app.services import agent_mail_install_service, companion_paths, opencode_version
from app.services import factory_audit_service
from app.services.agent_mail_service import (
    MailAuthorityError,
    MailDeliveryIntegrityError,
    MailWakeError,
    agent_mail_service,
)
from app.services.github_dispatch_service import github_dispatch_service
from app.services.github_effort_limit_service import effort_limit_service
from app.services.mail_redaction import redact_lease_message, redact_lease_thread
from app.services.principal import Principal
from app.services.user_sessions import signin_enabled
from app.services.github_approval_service import (
    GithubApprovalError,
    GithubPlanRefusalRecorded,
    github_approval_service,
)

logger = logging.getLogger(__name__)

from app.services.github_coordination_service import CoordinationError
from app.services.github_issue_difficulty_service import set_issue_difficulty

router = APIRouter()


@router.post("/required-check-watch")
async def watch_required_checks(request: MailRequiredCheckWatchCreate,
    session: MailAgentSession = Depends(require_mail_session), db: AsyncSession = Depends(get_db)):
    from app.services.github_ci_watch_service import github_ci_watch_service
    require_current_mail_session(session)
    try:
        return await github_ci_watch_service.register(db, **request.model_dump(),
            actor_member_id=session.member_id, session=session)
    except PermissionError as exc:
        await db.rollback()
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(exc) if str(exc) in {
            "full_head_required", "stale_check_watch_context", "named_required_checks_required",
            "current_pr_head_required", "check_watch_policy_changed", "reviewer_not_current_team_member",
            "settled_head_amendment_required",
        } else "check_watch_unavailable") from None

async def require_mail_director(
    x_synth_city_operator_token: Optional[str] = Header(default=None),
) -> None:
    """Require the Director key when the installation has configured one."""
    if settings.operator_token:
        await require_operator(x_synth_city_operator_token)


_INITIAL_APPROVAL_MAX_ATTEMPTS = 2


async def mail_read_session(
    request: Request,
    x_synth_city_session_token: Optional[str] = Header(default=None),
    x_synth_city_operator_token: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> Optional[MailAgentSession]:
    """Accept an authenticated web read, Mail session, or legacy Director key."""
    if x_synth_city_operator_token is not None:
        await require_mail_director(x_synth_city_operator_token)
    if x_synth_city_session_token is not None:
        return await require_mail_session(await mail_session(x_synth_city_session_token, db))
    if (isinstance(read_identity(request), Principal)
            or x_synth_city_operator_token is not None or not settings.operator_token
            or not settings.mail_capability_tokens_required):
        return None
    await require_operator(x_synth_city_operator_token)
    return None


async def require_mail_install_operator(
    request: Request,
    x_synth_city_operator_token: Optional[str] = Header(default=None),
) -> None:
    """Protect install information in strict mode and validate supplied keys."""
    if settings.operator_token and (settings.mail_capability_tokens_required or x_synth_city_operator_token is not None):
        await require_operator(x_synth_city_operator_token, request=request)


def _approval_response(request) -> GithubApprovalRequestResponse:
    return GithubApprovalRequestResponse(
        id=request.id,
        work_item_id=request.work_item_id,
        request_kind=request.request_kind,
        dispatch_nonce=request.dispatch_nonce,
        approval_round=request.approval_round,
        owner_member_id=request.owner_member_id,
        leader_member_id=request.leader_member_id,
        request_message_id=request.request_message_id,
        decision_message_id=request.decision_message_id,
        scope_revision_id=request.scope_revision_id,
        status=request.status,
        reason=request.reason,
        created_at=request.created_at,
        decided_at=request.decided_at,
        superseded_at=request.superseded_at,
    )


def _redact_generic_continuation_message(
    message: MailMessageResponse,
) -> MailMessageResponse:
    payload = message.payload
    if not isinstance(payload, dict) or payload.get("request_kind") != "continuation":
        return message
    scope_revision = payload.get("scope_revision")
    if not isinstance(scope_revision, dict):
        return message
    visible_keys = {
        "execution_target",
        "phase",
        "revision",
        "scope_revision_id",
    }
    redacted_payload = dict(payload)
    redacted_payload["scope_revision"] = {
        key: value
        for key, value in scope_revision.items()
        if key in visible_keys
    }
    return message.model_copy(update={"payload": redacted_payload})


def _redact_generic_continuation_thread(
    thread: MailThreadResponse,
) -> MailThreadResponse:
    return MailThreadResponse(
        root=_redact_generic_continuation_message(thread.root),
        replies=[
            _redact_generic_continuation_message(reply)
            for reply in thread.replies
        ],
    )


@router.get("/authentication-status", response_model=dict[str, bool])
async def authentication_status():
    """Public mode discovery contains no credential, Mail or launch data."""
    return {"director_key_configured": bool(settings.operator_token)}


@router.get("/team", response_model=TeamListResponse)
async def get_team(
    sync: bool = True,
    session: Optional[MailAgentSession] = Depends(mail_read_session),
    db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    """Team roster with sessions and inbox counts."""
    if sync:
        await agent_mail_service.sync_observed_sessions(db)
    members = await agent_mail_service.list_team(db)
    team_scope = read_team_scope(request)
    sessions = (await db.execute(select(MailAgentSession))).scalars().all()
    wake_enabled_by_session = {
        session.id: session.wake_enabled for session in sessions
    }
    return TeamListResponse(
        members=[
            member.model_copy(
                update={
                    "sessions": [
                        session.model_copy(
                            update={
                                "wake_enabled": wake_enabled_by_session.get(
                                    session.id, False
                                )
                            }
                        )
                        for session in member.sessions
                    ]
                }
            )
            for member in members
            if team_scope is None or member.team_preset_id in team_scope
        ]
    )


@router.patch("/members/{member_id}", response_model=MailMemberResponse)
async def update_member(
    member_id: int,
    update: MailMemberUpdate,
    db: AsyncSession = Depends(get_db),
):
    member = await db.get(MailTeamMember, member_id)
    if member is None:
        raise HTTPException(status_code=404, detail="Member not found")
    if update.display_name is not None:
        member.display_name = update.display_name.strip() or member.display_name
    if update.role is not None:
        member.role = update.role.strip() or None
    if update.charter is not None:
        member.charter = update.charter.strip() or None
    member.updated_at = datetime.utcnow()
    await db.commit()
    members = await agent_mail_service.list_team(db)
    found = next((candidate for candidate in members if candidate.id == member_id), None)
    if found is None:
        raise HTTPException(status_code=404, detail="Member not found")
    return found


@router.post("/supervisor/messages", response_model=MailMessageResponse)
async def send_current_supervisor_message(
    request: SupervisorMessageRequest,
    session: MailAgentSession = Depends(require_mail_session), db: AsyncSession = Depends(get_db),
):
    from app.services.agent_team_supervisor_service import send_supervisor_message
    try:
        return redact_lease_message(await send_supervisor_message(db, session, request))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="supervisor_address_not_bound") from exc


@router.post("/messages", response_model=MailMessageResponse)
async def send_message(
    request: MailMessageCreate,
    session: MailAgentSession = Depends(require_mail_session),
    db: AsyncSession = Depends(get_db),
):
    if (
        request.kind == "broadcast"
        or (request.recipient_member_id is None and request.thread_root_id is None)
    ):
        raise HTTPException(status_code=403, detail="broadcast_not_authorized")
    if request.audience_type is not None or request.audience_id is not None:
        raise HTTPException(status_code=403, detail="audience_not_authorized")
    if (
        request.sender_member_id is not None
        and request.sender_member_id != session.member_id
    ):
        raise HTTPException(status_code=403, detail="sender_not_token_holder")
    if request.thread_root_id is not None:
        await _require_member_thread(db, request.thread_root_id, session.member_id)
    request = request.model_copy(update={"sender_member_id": session.member_id})
    try:
        return await agent_mail_service.send_message(
            db,
            request,
            authenticated_sender_member_id=session.member_id,
        )
    except MailAuthorityError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="thread_not_authorized") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/broadcasts", response_model=MailMessageResponse)
async def send_operator_global_broadcast(
    request: MailMessageCreate,
    db: AsyncSession = Depends(get_db),
):
    if (
        request.audience_type != "operator_global"
        or request.audience_id != "global"
        or request.sender_member_id is not None
        or request.recipient_member_id is not None
        or request.thread_root_id is not None
        or request.decision is not None
    ):
        raise HTTPException(status_code=400, detail="operator_global_audience_required")
    operator_request = MailMessageCreate(
        kind="broadcast",
        subject=request.subject,
        body_markdown=request.body_markdown,
        payload=request.payload,
        audience_type="operator_global",
        audience_id="global",
    )
    try:
        return await agent_mail_service.send_message(
            db,
            operator_request,
            operator_authorized=True,
            sender_type="director",
        )
    except MailAuthorityError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _persist_initial_approval(
    request: MailApprovalRequestCreate,
    session: MailAgentSession,
    db: AsyncSession,
) -> GithubApprovalRequestResponse:
    """Commit authority, Mail and linkage together, before any external wake."""
    item = await db.get(GithubWorkItem, request.work_item_id, populate_existing=True)
    if item is None:
        raise HTTPException(status_code=404, detail="work_item_not_found")
    if item.dispatch_nonce != request.dispatch_nonce:
        raise HTTPException(status_code=409, detail="stale_nonce")
    try:
        # The Leader sees the companion paths the map adds; an existing request keeps the ones it was shown.
        plan_metadata = await github_approval_service.initial_plan_metadata(
            db, item, request.summary, request.plan_metadata)
        approval, _created = await github_approval_service.create_initial_request(
            db,
            item,
            authenticated_owner_member_id=session.member_id,
            summary=request.summary,
            plan_metadata=plan_metadata,
            commit=False,
        )
        request_delivery_key = f"github-approval:{approval.id}:request"
        if approval.request_message_id is not None:
            linked_message = await db.get(MailMessage, approval.request_message_id)
            if (
                linked_message is None
                or not github_approval_service.matches_linked_request_message(
                    approval,
                    linked_message,
                    delivery_key=request_delivery_key,
                )
            ):
                raise GithubApprovalError("approval_request_link_mismatch")
        if approval.status != "pending":
            await db.commit()
            return _approval_response(approval)
        if approval.request_message_id is None:
            # A legacy pending row may already be durable. Establish an outer
            # write transaction before Mail's SAVEPOINT, and recheck the attempt.
            guard = await db.execute(
                update(GithubWorkItem)
                .where(
                    GithubWorkItem.id == item.id,
                    GithubWorkItem.dispatch_nonce == approval.dispatch_nonce,
                    GithubWorkItem.approval_round_count == approval.approval_round,
                    GithubWorkItem.owner_slot_id == session.team_slot_id,
                    GithubWorkItem.dispatch_status != "escalated",
                )
                .values(updated_at=GithubWorkItem.updated_at)
                .execution_options(synchronize_session=False)
            )
            if guard.rowcount != 1:
                raise GithubApprovalError("stale_approval_context")
            await db.refresh(approval)
            if approval.status != "pending":
                raise GithubApprovalError("request_not_pending")
            message = await agent_mail_service.send_message(
                db,
                MailMessageCreate(
                    kind="context_request",
                    sender_member_id=approval.owner_member_id,
                    recipient_member_id=approval.leader_member_id,
                    subject=f"Approval request for work item {item.id}",
                    body_markdown=companion_paths.plan_body(request.summary.strip(), plan_metadata),
                    payload={
                        "approval_request_id": approval.id,
                        "approval_round": approval.approval_round,
                        "dispatch_nonce": approval.dispatch_nonce,
                        "plan_metadata": plan_metadata,
                        "request_kind": approval.request_kind,
                        "summary": request.summary.strip(),
                        "work_item_id": approval.work_item_id,
                    },
                ),
                authenticated_sender_member_id=session.member_id,
                delivery_key=request_delivery_key,
                auto_nudge=False,
                commit=False,
            )
            link_result = await db.execute(
                update(GithubApprovalRequest)
                .where(
                    GithubApprovalRequest.id == approval.id,
                    GithubApprovalRequest.status == "pending",
                    GithubApprovalRequest.request_message_id.is_(None),
                )
                .values(request_message_id=message.id)
                .execution_options(synchronize_session=False)
            )
            await db.refresh(approval)
            if link_result.rowcount != 1 and not (
                approval.status == "pending"
                and approval.request_message_id == message.id
            ):
                root = await db.get(MailMessage, message.id)
                if root is not None and root.request_status == "pending":
                    root.request_status = "superseded"
                    await db.commit()
                raise GithubApprovalError("request_not_pending")
        await db.refresh(approval)
        if approval.status != "pending":
            if approval.status in {"approved", "rejected"}:
                return _approval_response(approval)
            raise GithubApprovalError("request_not_pending")
        response = _approval_response(approval)
        await db.commit()
        return response
    except GithubPlanRefusalRecorded as exc:
        await db.commit()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except GithubApprovalError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except MailAuthorityError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except MailDeliveryIntegrityError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


def _is_sqlite_busy(db: AsyncSession, exc: OperationalError) -> bool:
    if db.get_bind().dialect.name != "sqlite":
        return False
    code = getattr(exc.orig, "sqlite_errorcode", None)
    if isinstance(code, int):
        return (code & 0xFF) == sqlite3.SQLITE_BUSY
    # Older Python/driver combinations do not supply extended error codes.
    return (
        isinstance(exc.orig, sqlite3.OperationalError)
        and str(exc.orig) == "database is locked"
    )


class MailPreflightRequest(BaseModel):
    """A plan, amendment or continuation request to check. Fields mirror the submit tools."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["initial_plan", "scope_amendment", "continuation"]
    work_item_id: int
    dispatch_nonce: str
    summary: Any = ""
    plan_metadata: Any = Field(default_factory=dict)
    phase: Any = None
    execution_target: Any = None
    # Typed loosely on purpose: a wrong type is a problem to report, not a 422 that hides the rest.
    allowed_paths: Any = Field(default_factory=list)
    allowed_actions: Any = Field(default_factory=list)
    allowed_commands: Any = Field(default_factory=list)
    prohibited_actions: Any = Field(default_factory=list)
    max_failed_heads: Any = None
    tool_fallbacks: Any = Field(default_factory=dict)
    estimate_active_minutes: Any = None
    lease_token: Optional[str] = None


@router.post("/preflight-request")
async def preflight_request(
    request: MailPreflightRequest,
    session: MailAgentSession = Depends(require_mail_session),
    db: AsyncSession = Depends(get_db),
):
    """Report every mechanical problem of a request before it is submitted (#937).

    Read-only: it creates no request, Mail, nudge or audit row. Only the item's owner may ask, and
    neither the nonce nor the lease token is echoed back.
    """
    item = await db.get(GithubWorkItem, request.work_item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="work_item_not_found")
    if session.team_slot_id is None or item.owner_slot_id != session.team_slot_id:
        raise HTTPException(status_code=403, detail="not_item_owner")
    scope = await db.get(TeamGithubScope, item.scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="scope_not_found")
    try:
        blocking = await agent_mail_service.blocking_unread_authority(db, session.member_id)
    except Exception as exc:
        logger.warning("preflight mail check failed: %s", exc)
        blocking = None
    result = request_preflight.preflight(
        request.kind, summary=request.summary, scope=scope, plan_metadata=request.plan_metadata,
        phase=request.phase, attempt_phase=item.attempt_phase, execution_target=request.execution_target,
        allowed_paths=request.allowed_paths, allowed_actions=request.allowed_actions,
        allowed_commands=request.allowed_commands, prohibited_actions=request.prohibited_actions,
        max_failed_heads=request.max_failed_heads, tool_fallbacks=request.tool_fallbacks,
        estimate=request.estimate_active_minutes,
        unread_authority_message_id=blocking.id if blocking is not None else None)
    if item.dispatch_nonce != request.dispatch_nonce:
        result.problems.insert(0, request_preflight.problem("stale_nonce"))
    if request.lease_token is not None:
        workspace = (await db.execute(
            select(GithubWorkspace).where(
                GithubWorkspace.scope_id == scope.id, GithubWorkspace.leased_item_id == item.id)
        )).scalar_one_or_none()
        if (workspace is None or workspace.lease_token is None
                or not hmac.compare_digest(workspace.lease_token, request.lease_token)):
            result.problems.insert(0, request_preflight.problem("lease_token_mismatch", 403))
    # The recorded estimate and effort limit (#968): read-only numbers, beside the findings and never part of them.
    return {**result.as_dict(), "effort": effort_limit_service.effort_view(item, scope)}


@router.put("/work-items/{work_item_id}/difficulty", response_model=IssueDifficultyProvenance)
async def set_leader_issue_difficulty(
    work_item_id: int,
    request: IssueDifficultyWrite,
    session: MailAgentSession = Depends(require_mail_session),
    db: AsyncSession = Depends(get_db),
):
    require_current_mail_session(session)
    try:
        return await set_issue_difficulty(db, work_item_id, request.difficulty, source="leader", session=session)
    except CoordinationError as exc:
        raise HTTPException(exc.status, detail=exc.code) from exc


@router.post(
    "/approval-requests",
    response_model=GithubApprovalRequestResponse,
)
async def request_work_item_approval(
    request: MailApprovalRequestCreate,
    session: MailAgentSession = Depends(require_mail_session),
    db: AsyncSession = Depends(get_db),
):
    session_id = session.id
    # Allow one fresh-transaction retry; never an unbounded repair loop.
    for attempt in range(1, _INITIAL_APPROVAL_MAX_ATTEMPTS + 1):
        try:
            current_session = await db.get(
                MailAgentSession, session_id, populate_existing=True
            )
            if current_session is None:
                raise HTTPException(status_code=401, detail="session_token_invalid")
            require_current_mail_session(current_session)
            response = await _persist_initial_approval(request, current_session, db)
            break
        except OperationalError as exc:
            retryable = _is_sqlite_busy(db, exc)
            await db.rollback()
            if not retryable:
                raise
            logger.warning(
                "initial_approval_sqlite_busy work_item_id=%s attempt=%s "
                "sqlite_code=%s sqlite_name=%s",
                request.work_item_id,
                attempt,
                getattr(exc.orig, "sqlite_errorcode", None),
                getattr(exc.orig, "sqlite_errorname", None),
            )
            if attempt == _INITIAL_APPROVAL_MAX_ATTEMPTS:
                raise HTTPException(
                    status_code=503,
                    detail="approval_database_busy",
                    headers={"Retry-After": "1"},
                ) from exc
            await asyncio.sleep(0.1)
        except Exception:
            await db.rollback()
            raise

    if response.status == "pending":
        try:
            await agent_mail_service.auto_nudge_members(
                db, {response.leader_member_id}, message_ids=[response.request_message_id],
            )
        except Exception as exc:
            # The message is durable. A best-effort wake is not a submission
            # failure and must never cause a database transaction to be replayed.
            await db.rollback()
            logger.warning(
                "initial_approval_wake_failed work_item_id=%s request_id=%s "
                "error_type=%s",
                response.work_item_id, response.id, type(exc).__name__,
            )
    return response


@router.post("/decisions", response_model=MailMessageResponse)
async def decide_work_item(
    request: MailDecisionRequest,
    session: MailAgentSession = Depends(require_mail_session),
    db: AsyncSession = Depends(get_db),
):
    item = await db.get(GithubWorkItem, request.work_item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="work_item_not_found")
    if item.dispatch_nonce != request.dispatch_nonce:
        raise HTTPException(status_code=409, detail="stale_nonce")
    scope = await db.get(TeamGithubScope, item.scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="scope_not_found")
    # C08: the authenticated Leader session is the decision actor. Scalars
    # are captured before any await; a refusal may expire loaded rows.
    actor = factory_audit_service.derive_actor(
        actor_kind="member", member_id=session.member_id, session_id=session.id)
    decision_item_id = item.id
    decision_scope_id = item.scope_id
    decided = False
    escalated_rejection = item.dispatch_status == "escalated" and request.decision == "rejected"
    reroute = request.reassign_to_slot_id is not None
    try:
        approval, _decided = await github_approval_service.decide(
            db,
            item,
            authenticated_leader_member_id=session.member_id,
            decision=request.decision,
            reason=request.reason,
            request_id=request.approval_request_id,
            actor=actor,
            reassign_to_slot_id=request.reassign_to_slot_id,
        )
        decided = True
        decision_delivery_key = f"github-approval:{approval.id}:decision"
        decision_message = github_approval_service.initial_decision_message(approval, request.reassign_to_slot_id)
        linked_message = None
        if approval.decision_message_id is not None:
            linked_message = await db.get(MailMessage, approval.decision_message_id)
            if (
                linked_message is None
                or linked_message.delivery_key != decision_delivery_key
            ):
                raise GithubApprovalError("approval_decision_link_mismatch")
        if (reroute or escalated_rejection) and linked_message is not None:
            if not await agent_mail_service._same_delivery(
                db, linked_message, decision_message, sender_actor_id=None, sender_type="member",
                operator_authorized=False,
            ):
                raise GithubApprovalError("approval_decision_link_mismatch")
            message = linked_message
        else:
            message = await agent_mail_service.send_authoritative_decision(
                db, decision_message, authenticated_sender_member_id=session.member_id,
                approval_round=approval.approval_round, delivery_key=decision_delivery_key,
            )
            if approval.decision_message_id is None:
                approval.decision_message_id = message.id
                await db.commit()
                await db.refresh(approval)
            elif approval.decision_message_id != message.id:
                raise GithubApprovalError("approval_decision_link_mismatch")
        # C09: the decision notice is settled; its fact is separate from the
        # decision fact and keyed by the stable decision delivery key.
        await _record_decision_notice(
            db, actor=actor, scope_id=decision_scope_id, item_id=decision_item_id,
            request_id=request.approval_request_id, outcome="applied",
            reason="decision notice delivered")
        if not (reroute or escalated_rejection):
            await github_dispatch_service.apply_approval_decision(
                db,
                item,
                scope,
                decision=request.decision,
                approval_round=approval.approval_round,
                dispatch_nonce=approval.dispatch_nonce,
                owner_member_id=approval.owner_member_id,
            )
        await agent_mail_service.auto_nudge_members(
            db,
            {approval.owner_member_id},
            message_ids=[message.id],
        )
    except Exception as exc:
        if not decided:
            if reroute:
                await db.rollback()
            if isinstance(exc, GithubApprovalError) and exc.status_code != 404:
                # C09: an authenticated decision refusal is recorded.
                await factory_audit_service.record_observation(
                    db,
                    event_kind="approval_decision",
                    source="agent_mail.decide_work_item",
                    occurred_at=datetime.utcnow(),
                    actor=actor,
                    scope_id=decision_scope_id,
                    item_id=decision_item_id,
                    request_id=request.approval_request_id,
                    action_outcome="rejected",
                    sanitized_reason=exc.detail,
                    correlation_id=(
                        f"approval_decision:rejected:{request.approval_request_id}:{exc.detail}"
                    ),
                )
        elif isinstance(exc, (MailAuthorityError, MailDeliveryIntegrityError)) or not isinstance(
            exc, (GithubApprovalError, ValueError)
        ):
            # The committed decision stands; its notice or follow-on transition
            # is unsettled and is never replayed by the ledger.
            await _record_decision_notice(
                db, actor=actor, scope_id=decision_scope_id, item_id=decision_item_id,
                request_id=request.approval_request_id, outcome="uncertain",
                reason="decision notice or transition unsettled after commit",
                observe=True)
        if isinstance(exc, GithubApprovalError):
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        if isinstance(exc, (MailAuthorityError, MailDeliveryIntegrityError)):
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        raise
    return await agent_mail_service._message_response(db, message, for_member_id=None)


async def _record_decision_notice(
    db: AsyncSession,
    *,
    actor: dict,
    scope_id: int | None,
    item_id: int,
    request_id: int,
    outcome: str,
    reason: str,
    observe: bool = False,
) -> None:
    """C09: one initial-decision notice fact per outcome, never masking it."""
    operation_id = f"approval_decision_notice:request:{request_id}:{outcome}"
    fields = dict(
        event_kind="approval_decision_notification",
        source="agent_mail.decide_work_item",
        occurred_at=datetime.utcnow(),
        actor=actor,
        scope_id=scope_id,
        item_id=item_id,
        request_id=request_id,
        action_outcome=outcome,
        sanitized_reason=reason,
        operation_id=operation_id,
        correlation_id=operation_id,
    )
    if observe:
        await factory_audit_service.record_observation(db, **fields)
        return
    try:
        await factory_audit_service.record_event(db, **fields)
        await db.commit()
    except Exception:
        await db.rollback()


class MailEffortExtensionRequest(BaseModel):
    work_item_id: int
    dispatch_nonce: str
    minutes: Any = None
    reason: Any = None
    expected_extension_minutes: Any = None
    evidence: Any = None


@router.post("/effort-extensions")
async def extend_effort_limit(
    request: MailEffortExtensionRequest,
    session: MailAgentSession = Depends(require_mail_session),
    db: AsyncSession = Depends(get_db),
):
    """One Leader extension step of an item's effort limit (#938, #1101), guarded by the expected total (#1100)."""
    from app.services.github_effort_limit_service import EffortLimitError, effort_limit_service

    try:
        result = await effort_limit_service.extend(
            db, work_item_id=request.work_item_id, dispatch_nonce=request.dispatch_nonce,
            leader_member_id=session.member_id, minutes=request.minutes, reason=request.reason,
            expected_extension_minutes=request.expected_extension_minutes, evidence=request.evidence)
    except EffortLimitError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc
    return result


@router.post("/continuation-decisions", response_model=MailMessageResponse)
async def decide_work_item_continuation(
    request: MailContinuationDecisionRequest,
    session: MailAgentSession = Depends(require_mail_session),
    db: AsyncSession = Depends(get_db),
):
    item = await db.get(GithubWorkItem, request.work_item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="work_item_not_found")
    if item.dispatch_nonce != request.dispatch_nonce:
        raise HTTPException(status_code=409, detail="stale_nonce")
    # C08: the authenticated Leader session is the actor of the decision and
    # of a resulting hold, never the operator.
    actor = factory_audit_service.derive_actor(
        actor_kind="member", member_id=session.member_id, session_id=session.id)
    decision_item_id = item.id
    decision_scope_id = item.scope_id
    decided = False
    revision_id = None
    try:
        approval, revision, _decided = (
            await github_approval_service.decide_continuation(
                db,
                item,
                authenticated_leader_member_id=session.member_id,
                decision=request.decision,
                reason=request.reason,
                request_id=request.approval_request_id,
                actor=actor,
            )
        )
        decided = True
        revision_id = revision.id
        async with github_approval_service.continuation_transport_lock(approval.id):
            linked, decision_linked = (
                await github_approval_service.ensure_continuation_decision_message(
                    db,
                    item,
                    approval,
                    revision,
                )
            )
            if decision_linked:
                await _record_continuation_notice(
                    db, "continuation_decision_notification", actor=actor,
                    scope_id=decision_scope_id, item_id=decision_item_id,
                    request_id=request.approval_request_id, revision_id=revision_id,
                    outcome="applied", reason="continuation decision notice delivered")
            message = await agent_mail_service._message_response(
                db,
                linked,
                for_member_id=None,
            )
            if approval.status == "approved":
                if not await github_approval_service.expire_continuation_if_needed(
                    db,
                    approval,
                    revision,
                ):
                    _revision, delivered = (
                        await github_approval_service.deliver_approved_continuation(
                            db,
                            item,
                            approval,
                            revision,
                        )
                    )
                    if delivered:
                        await _record_continuation_notice(
                            db, "continuation_delivery_notification", actor=actor,
                            scope_id=decision_scope_id, item_id=decision_item_id,
                            request_id=request.approval_request_id, revision_id=revision_id,
                            outcome="applied", reason="approved revision delivered")
            elif decision_linked:
                await agent_mail_service.auto_nudge_members(
                    db,
                    {approval.owner_member_id},
                    message_ids=[linked.id],
                )
    except Exception as exc:
        if not decided:
            if isinstance(exc, GithubApprovalError) and exc.status_code != 404:
                # C09: an authenticated decision refusal is recorded.
                await factory_audit_service.record_observation(
                    db,
                    event_kind="continuation_decision",
                    source="agent_mail.decide_work_item_continuation",
                    occurred_at=datetime.utcnow(),
                    actor=actor,
                    scope_id=decision_scope_id,
                    item_id=decision_item_id,
                    request_id=request.approval_request_id,
                    action_outcome="rejected",
                    sanitized_reason=exc.detail,
                    correlation_id=(
                        f"continuation_decision:rejected:{request.approval_request_id}:"
                        f"{exc.detail}"
                    ),
                )
        else:
            # The committed decision stands; its notice or delivery is
            # unsettled and is never replayed by the ledger.
            await _record_continuation_notice(
                db, "continuation_decision_notification", actor=actor,
                scope_id=decision_scope_id, item_id=decision_item_id,
                request_id=request.approval_request_id, revision_id=revision_id,
                outcome="uncertain", reason="decision notice or delivery unsettled after commit",
                observe=True)
        if isinstance(exc, GithubApprovalError):
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        if isinstance(exc, (MailAuthorityError, MailDeliveryIntegrityError)):
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        raise
    return message


async def _record_continuation_notice(
    db: AsyncSession,
    event_kind: str,
    *,
    actor: dict,
    scope_id: int | None,
    item_id: int,
    request_id: int,
    revision_id: int | None,
    outcome: str,
    reason: str,
    observe: bool = False,
) -> None:
    """C09: one continuation notice fact per outcome, never masking it."""
    operation_id = f"{event_kind}:request:{request_id}:{outcome}"
    fields = dict(
        event_kind=event_kind,
        source="agent_mail.decide_work_item_continuation",
        occurred_at=datetime.utcnow(),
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
    if observe:
        await factory_audit_service.record_observation(db, **fields)
        return
    try:
        await factory_audit_service.record_event(db, **fields)
        await db.commit()
    except Exception:
        await db.rollback()


@router.get("/messages", response_model=list[MailMessageResponse])
async def list_messages(
    session: Optional[MailAgentSession] = Depends(mail_read_session),
    db: AsyncSession = Depends(get_db),
):
    return [
        redact_lease_message(_redact_generic_continuation_message(message))
        for message in await agent_mail_service.list_root_messages(
            db, for_member_id=session.member_id if session else None,
        )
    ]


@router.get("/messages/{message_id}/thread", response_model=MailThreadResponse)
async def get_thread(
    message_id: int,
    member_id: Optional[int] = None,
    session: Optional[MailAgentSession] = Depends(mail_read_session),
    db: AsyncSession = Depends(get_db),
):
    if session is not None and member_id is not None and member_id != session.member_id:
        raise HTTPException(status_code=403, detail="member_not_token_holder")
    try:
        return redact_lease_thread(_redact_generic_continuation_thread(
            await agent_mail_service.get_thread(
                db,
                message_id,
                for_member_id=session.member_id if session else member_id,
            )
        ))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="thread_not_authorized") from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


async def _require_member_thread(db, message_id, member_id):
    try:
        await agent_mail_service.require_member_thread(db, message_id, member_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="thread_not_authorized") from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/messages/{message_id}/read")
async def mark_read(
    message_id: int,
    body: dict[str, Any] = Body(default_factory=dict),
    session: MailAgentSession = Depends(require_mail_session),
    db: AsyncSession = Depends(get_db),
):
    claimed = body.get("member_id")
    if claimed is not None and claimed != session.member_id:
        raise HTTPException(status_code=403, detail="member_not_token_holder")
    await _require_member_thread(db, message_id, session.member_id)
    await agent_mail_service.mark_read(db, message_id, session.member_id)
    return {"ok": True}


@router.post("/messages/{message_id}/ack")
async def ack_message(
    message_id: int,
    body: dict[str, Any] = Body(default_factory=dict),
    session: MailAgentSession = Depends(require_mail_session),
    db: AsyncSession = Depends(get_db),
):
    claimed = body.get("member_id")
    if claimed is not None and claimed != session.member_id:
        raise HTTPException(status_code=403, detail="member_not_token_holder")
    await _require_member_thread(db, message_id, session.member_id)
    await agent_mail_service.ack_message(db, message_id, session.member_id)
    return {"ok": True}


class MailWakeRequest(BaseModel):
    force: bool = False
    reason: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{2,63}$")


class MailWakeParticipationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    wake_enabled: bool
    reason: str = Field(pattern=r"^[a-z][a-z0-9_]{2,63}$")


@router.patch("/sessions/{session_id}/wake-participation")
async def set_session_wake_participation(
    session_id: int,
    body: MailWakeParticipationRequest,
    db: AsyncSession = Depends(get_db),
):
    session = await db.get(MailAgentSession, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    try:
        updated = await agent_mail_service.set_wake_enabled(
            db,
            session_id,
            body.wake_enabled,
            actor_type="operator",
            reason_code=body.reason,
        )
    except MailWakeError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc
    return {"session_id": updated.id, "wake_enabled": updated.wake_enabled}


@router.post("/members/{member_id}/queue-inbox-check")
async def queue_inbox_check(
    member_id: int,
    request: Request,
    body: MailWakeRequest = Body(default_factory=MailWakeRequest),
    db: AsyncSession = Depends(get_db),
):
    # The table guard admits the member's own Mail session, a Director of the member's team, or the key (#2262).
    # It has already refused a Mail token sent with a key, and a request with no credential.
    identity = route_authority_identity(request)
    actor_session_id = None
    if isinstance(identity, MailAgentSession):
        actor_type, source = "session", "manual_session"
        actor_session_id = identity.id
    elif isinstance(identity, Principal) and identity.credential == "emergency_key":
        actor_type, source = "operator", "manual_operator"
    elif isinstance(identity, Principal):
        actor_type, source = "director", "manual_director"
    else:
        raise HTTPException(status_code=500, detail="Route authority is not configured")
    try:
        if actor_type == "session" and identity.member_id != member_id:
            raise HTTPException(status_code=403, detail="wake_member_forbidden")
        if body.force and actor_type != "operator":
            raise HTTPException(status_code=403, detail="wake_force_operator_only")
        if body.force and not body.reason:
            raise HTTPException(status_code=400, detail="wake_force_reason_required")
        result = await agent_mail_service.queue_inbox_check(
            db, member_id,
            actor_type=actor_type,
            actor_session_id=actor_session_id,
            force=body.force,
            reason_code=body.reason or "manual_inbox_check",
        )
        return {"ok": True, **result}
    except HTTPException as exc:
        await agent_mail_service.record_wake_denial(
            db, member_id,
            actor_type=actor_type,
            actor_session_id=actor_session_id,
            source=source,
            reason_code=body.reason,
            failure_code=str(exc.detail),
        )
        raise
    except MailWakeError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc


@router.get("/wake-attempts")
async def list_wake_attempts(
    member_id: int | None = None,
    limit: int = 50,
    _operator: None = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    if limit < 1 or limit > 200:
        raise HTTPException(status_code=422, detail="wake_audit_limit_invalid")
    query = select(MailWakeAttempt).order_by(MailWakeAttempt.id.desc()).limit(limit)
    if member_id is not None:
        query = query.where(MailWakeAttempt.member_id == member_id)
    attempts = (await db.execute(query)).scalars().all()
    return {"attempts": [
        {
            "id": entry.id,
            "member_id": entry.member_id,
            "actor_type": entry.actor_type,
            "actor_session_id": entry.actor_session_id,
            "source": entry.source,
            "reason_code": entry.reason_code,
            "correlation_id": entry.correlation_id,
            "target_session_id": entry.target_session_id,
            "target_pane_id": entry.target_pane_id,
            "unread_count": entry.unread_count,
            "pending_count": entry.pending_count,
            "result": entry.result,
            "failure_code": entry.failure_code,
            "created_at": format_utc_time(entry.created_at),
        }
        for entry in attempts
    ]}


@router.post("/agent/register", response_model=MailAgentRegisterResponse)
async def register_agent(
    http_request: Request,
    request: MailAgentRegisterRequest,
    x_synth_city_session_token: Optional[str] = Header(default=None),
    x_synth_city_proposed_session_token: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await _register_agent(
            http_request, request, x_synth_city_session_token, x_synth_city_proposed_session_token, db)
    except HTTPException as exc:
        if exc.detail in {"token_required_for_rebind", "session_token_invalid", "session_token_stale"}:
            await agent_mail_service.note_refused_registration(
                db, request.session_key, resolve_request_pane(http_request),
                proposed=x_synth_city_proposed_session_token is not None)
        raise


async def _register_agent(
    http_request: Request, request: MailAgentRegisterRequest, token: str | None, proposed: str | None,
    db: AsyncSession,
) -> MailAgentRegisterResponse:
    if proposed is not None and (token is not None or not agent_mail_service.is_proposed_token(proposed)):
        raise HTTPException(status_code=401, detail="session_token_invalid")
    presented = token or proposed
    existing = await agent_mail_service.peek_session_by_key(db, request.session_key)
    if existing is not None and existing.closed_at is not None:
        raise HTTPException(status_code=409, detail="session_token_closed")
    hashless_rebind = existing is not None and existing.capability_token_hash is None
    if hashless_rebind and settings.mail_capability_tokens_required:
        raise HTTPException(status_code=409, detail="token_required_for_rebind")
    if (
        existing is not None
        and existing.capability_token_hash is not None
        and settings.mail_capability_tokens_required
    ):
        if not presented:
            raise HTTPException(status_code=409, detail="token_required_for_rebind")
        presented_hash = agent_mail_service.hash_capability_token(presented)
        if not hmac.compare_digest(existing.capability_token_hash, presented_hash):
            raise HTTPException(status_code=401, detail="session_token_invalid")

    claims_team_context = request.team_preset_id is not None or request.team_slot_id is not None
    requires_team = signin_enabled()
    if requires_team and not claims_team_context:
        raise HTTPException(status_code=409, detail="bind_unverifiable")
    # OpenCode registrations resolve the peer once, so the identity gate below
    # checks the same pane that is bound and stored.
    resolution = resolve_request_pane_detailed(http_request) if request.provider == "opencode-cli" else None
    pane = resolution.pane if resolution is not None else resolve_request_pane(http_request)
    if (
        existing is not None
        and existing.team_slot_id is not None
        and settings.mail_capability_tokens_required
        and (
            pane is None
            or existing.bound_pane_pid is None
            or existing.bound_pane_proc_start is None
            or pane.pane_pid != existing.bound_pane_pid
            or pane.pane_proc_start != existing.bound_pane_proc_start
        )
    ):
        raise HTTPException(status_code=401, detail="session_token_stale")

    binding = None
    if pane is None:
        if claims_team_context and settings.mail_capability_tokens_required:
            raise HTTPException(status_code=409, detail="bind_unverifiable")
    else:
        binding = await agent_mail_service.resolve_pane_binding(db, pane)
        if binding is None and claims_team_context:
            raise HTTPException(status_code=409, detail="bind_pending")
        if requires_team and (binding is None or binding.slot_id is None or binding.preset_id is None):
            raise HTTPException(status_code=409, detail="bind_pending")

    derived_slot_id = binding.slot_id if binding is not None else None
    if (
        request.team_slot_id is not None
        and derived_slot_id is not None
        and request.team_slot_id != derived_slot_id
    ):
        raise HTTPException(status_code=403, detail="slot_claim_mismatch")

    if request.provider == "opencode-cli":
        # OpenCode 2 or later only. Identity comes from the kernel-owned peer of
        # this socket and its ancestors, never from the claimed pid.
        if not opencode_version.member_gate_for_peer(resolution.pane, resolution.walked_pids).ready:
            raise HTTPException(status_code=409, detail=opencode_version.BLOCK_CODE)

    if request.provider == "omp-cli":
        from app.services.omp_activity_service import omp_registration_matches

        if (
            not settings.mail_capability_tokens_required or request.source != "mcp" or pane is None
            or not omp_registration_matches(pane, request.pid, request.cwd, derived_slot_id)
        ):
            raise HTTPException(status_code=409, detail="omp_mail_binding_unverified")

    request = request.model_copy(
        update={
            "team_slot_id": derived_slot_id,
            "team_preset_id": binding.preset_id if binding is not None else None,
        }
    )
    try:
        member, session = await agent_mail_service.register_session(
            db, request, pane=pane, require_existing_token=settings.mail_capability_tokens_required,
            capability_token=presented, proposed_token=proposed,
        )
        capability_token = (
            None if hashless_rebind else await agent_mail_service.ensure_capability_token(db, session)
        )
        # Returned only when it is this session's token: the lost reply of a first registration, or its repeat.
        if proposed is not None and session.capability_token_hash == agent_mail_service.hash_capability_token(proposed):
            capability_token = proposed
    except MailAuthorityError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    members = await agent_mail_service.list_team(db)
    member_resp = next(candidate for candidate in members if candidate.id == member.id)
    session_resp = next(
        candidate for candidate in member_resp.sessions if candidate.session_key == session.session_key
    )
    return MailAgentRegisterResponse(
        member=member_resp,
        session=session_resp,
        capability_token=capability_token,
    )


@router.post("/agent/close")
async def close_agent(
    session: MailAgentSession = Depends(close_mail_session),
    db: AsyncSession = Depends(get_db),
):
    await db.execute(update(MailAgentSession).where(
        MailAgentSession.id == session.id, MailAgentSession.closed_at.is_(None)
    ).values(closed_at=datetime.utcnow(), mailbox_status="offline", wake_enabled=False))
    await db.commit()
    return {"closed": True}


class DeadPaneRetirement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pane_pid: int = Field(gt=0)
    pane_proc_start: str = Field(pattern=r"^[0-9]+$")


@router.post("/sessions/retire-dead-pane")
async def retire_dead_pane(
    request: DeadPaneRetirement,
    _operator: None = Depends(route_authority_identity),
    db: AsyncSession = Depends(get_db),
):
    if peer_process.pane_is_alive_strict(request.pane_pid, request.pane_proc_start) is not False:
        raise HTTPException(status_code=409, detail="pane_not_confirmed_dead")
    await db.execute(sqlite_insert(MailPaneLifecycle).values(
        pane_pid=request.pane_pid, pane_proc_start=request.pane_proc_start,
        retired_at=datetime.utcnow(),
    ).on_conflict_do_update(
        index_elements=["pane_pid", "pane_proc_start"],
        set_={"retired_at": datetime.utcnow()},
    ))
    retired = await db.execute(update(MailAgentSession).where(
        MailAgentSession.bound_pane_pid == request.pane_pid,
        MailAgentSession.bound_pane_proc_start == request.pane_proc_start,
        MailAgentSession.closed_at.is_(None),
    ).values(closed_at=datetime.utcnow(), mailbox_status="offline", wake_enabled=False))
    await db.commit()
    return {"retired_count": retired.rowcount}


@router.get("/agent/inbox", response_model=MailInboxResponse)
async def agent_inbox(
    unread_only: bool = False,
    mark_read: bool = False,
    limit: int = 50,
    session: MailAgentSession = Depends(require_mail_session),
    db: AsyncSession = Depends(get_db),
):
    return await agent_mail_service.get_inbox(
        db,
        session.member_id,
        unread_only=unread_only,
        mark_read=mark_read,
        limit=limit,
        refresh_mcp_session=True,
    )


def _hook_provider(payload: dict) -> str:
    provider = str(payload.get("provider") or "claude-code")
    return provider if provider in {
        "claude-code", "codex-cli", "copilot-cli", "opencode-cli", "muse-cli", "antigravity-cli"} else "unknown"


def _hook_tool_name(payload: dict) -> Optional[str]:
    """The tool a PreToolUse hook names: agy sends toolCall.name, the others tool_name."""
    if _hook_provider(payload) == "antigravity-cli":
        call = payload.get("toolCall")
        name = call.get("name") if isinstance(call, dict) else None
        return name if isinstance(name, str) else None
    name = payload.get("tool_name")
    return name if isinstance(name, str) else None


def _record_antigravity_question_denied(payload: dict) -> None:
    """The member's own hook denied ask_question (#736). Records no question content."""
    conversation = payload.get("conversationId") or payload.get("session_id")
    logger.info("antigravity_question_denied conversation=%s team_slot=%s",
                str(conversation)[:64] if conversation else None, _payload_int(payload, "team_slot_id"))


def _hook_session_key(payload: dict) -> Optional[str]:
    session_id = payload.get("session_id")
    if not session_id:
        return None
    provider = _hook_provider(payload)
    prefix_by_provider = {
        "claude-code": "cc",
        "codex-cli": "codex",
        "copilot-cli": "copilot",
        "opencode-cli": "opencode",
        "muse-cli": "muse",
        "antigravity-cli": "antigravity",
    }
    prefix = prefix_by_provider.get(provider, "unknown")
    team_slot_id = _payload_int(payload, "team_slot_id")
    if team_slot_id is not None:
        return f"{prefix}:{session_id}:team-slot:{team_slot_id}"
    return f"{prefix}:{session_id}"


def _payload_int(payload: dict, key: str) -> Optional[int]:
    value = payload.get(key)
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def _register_from_hook(db: AsyncSession, payload: dict, http_request: Optional[Request] = None):
    session_key = _hook_session_key(payload)
    cwd = payload.get("cwd")
    if not session_key or not cwd:
        return None, None
    if _hook_provider(payload) == "opencode-cli":
        # OpenCode 2 or later only. The identity comes from the kernel-owned
        # peer of this request socket, never from the payload's pid.
        if http_request is None:
            return None, None
        resolution = resolve_request_pane_detailed(http_request)
        if not opencode_version.member_gate_for_peer(resolution.pane, resolution.walked_pids).ready:
            logger.warning("hook registration refused: %s", opencode_version.BLOCK_CODE)
            return None, None
    return await agent_mail_service.register_session(
        db,
        MailAgentRegisterRequest(
            source="hook",
            provider=_hook_provider(payload),
            cwd=cwd,
            session_key=session_key,
            pid=payload.get("pid"),
            team_preset_id=_payload_int(payload, "team_preset_id"),
            team_slot_id=_payload_int(payload, "team_slot_id"),
        ),
    )


async def _content_hook_session(db, token):
    if not settings.mail_capability_tokens_required and token is None:
        return None
    return await require_mail_session(await mail_session(token, db))


async def _bound_hook_mcp_session(
    db: AsyncSession, pane: peer_process.PeerPane, slot: AgentTeamSlot,
) -> MailAgentSession | None:
    return await db.scalar(
        select(MailAgentSession).join(MailTeamMember, MailTeamMember.id == MailAgentSession.member_id).where(
            MailAgentSession.source == "mcp",
            MailAgentSession.team_slot_id == slot.id,
            MailAgentSession.team_preset_id == slot.preset_id,
            MailTeamMember.team_slot_id == slot.id,
            MailTeamMember.team_preset_id == slot.preset_id,
            MailAgentSession.bound_pane_pid == pane.pane_pid,
            MailAgentSession.bound_pane_proc_start == pane.pane_proc_start,
            MailAgentSession.closed_at.is_(None),
        ).order_by(MailAgentSession.id.desc()).limit(1)
    )


async def _native_hook_session(request: Request, db: AsyncSession) -> MailAgentSession | None:
    pane = resolve_request_pane(request)
    if pane is None:
        return None
    slot = await agent_mail_service.native_hook_slot(db, pane)
    return await _bound_hook_mcp_session(db, pane, slot) if slot is not None else None


async def _native_hook_activity_target(
    db: AsyncSession, pane: peer_process.PeerPane | None, payload: dict,
) -> tuple[peer_process.PeerPane, AgentTeamSlot, str, str] | None:
    if pane is None:
        return None
    slot = await agent_mail_service.native_hook_slot(db, pane)
    if slot is None or _hook_provider(payload) != slot.provider:
        return None
    legacy_key = _hook_session_key({"provider": slot.provider, "session_id": payload.get("session_id")})
    if legacy_key is None:
        return None
    return pane, slot, f"{legacy_key}:team-slot:{slot.id}", legacy_key


def _hook_inbox_reminder(event):
    """The unauthenticated native hook contains no Mail data."""
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": "Check your Albiex Synth City inbox."}}


@router.post("/hooks/session-start")
async def hook_session_start(
    http_request: Request,
    payload: dict[str, Any] = Body(...),
    x_synth_city_session_token: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    try:
        native = signin_enabled()
        verified = await _native_hook_session(http_request, db) if native else None
        if native and verified is None:
            return _hook_inbox_reminder("SessionStart")
        session = verified if native else await _content_hook_session(db, x_synth_city_session_token)
    except HTTPException:
        return _hook_inbox_reminder("SessionStart")
    try:
        if session is not None:
            member_id = session.member_id
        else:
            member, session = await _register_from_hook(db, payload, http_request)
            if member is None:
                return {}
            member_id = member.id
        context = await agent_mail_service.build_session_start_context(
            db, member_id, session.session_key if session is not None else None,
            team_preset_id=verified.team_preset_id if verified is not None else None,
        )
        if not context:
            return {}
        return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}}
    except Exception as exc:
        logger.warning("session-start hook failed: %s", exc)
        return {}


@router.post("/hooks/user-prompt-submit")
async def hook_user_prompt_submit(
    http_request: Request,
    payload: dict[str, Any] = Body(...),
    x_synth_city_session_token: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    try:
        native = signin_enabled()
        verified = await _native_hook_session(http_request, db) if native else None
        if native and verified is None:
            return _hook_inbox_reminder("UserPromptSubmit")
        session = verified if native else await _content_hook_session(db, x_synth_city_session_token)
    except HTTPException:
        return _hook_inbox_reminder("UserPromptSubmit")
    try:
        if session is not None:
            session = await agent_mail_service.heartbeat_session(db, session.session_key)
        else:
            session_key = _hook_session_key(payload)
            if session_key is None:
                return {}
            session = await agent_mail_service.heartbeat_session(db, session_key)
            if session is None:
                _, session = await _register_from_hook(db, payload, http_request)
        if session is None:
            return {}
        context = await agent_mail_service.build_prompt_submit_context(db, session.member_id)
        if context is None:
            return {}
        return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context}}
    except Exception as exc:
        logger.warning("user-prompt-submit hook failed: %s", exc)
        return {}


@router.post("/hooks/session-end")
async def hook_session_end(
    http_request: Request,
    payload: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_db),
):
    try:
        if signin_enabled():
            target = await _native_hook_activity_target(db, resolve_request_pane(http_request), payload)
            if target is not None:
                await agent_mail_service.update_native_hook_session(db, *target, ended=True)
        elif (session_key := _hook_session_key(payload)) is not None:
            await agent_mail_service.mark_session_offline(db, session_key)
    except Exception as exc:
        logger.warning("session-end hook failed: %s", exc)
    return {}


@router.post("/hooks/input-wait")
async def hook_input_wait(
    http_request: Request,
    payload: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_db),
):
    """An OpenCode 2 member's open question or permission prompt (#732).

    Identity comes from the kernel: the request's peer chain must reach a tmux pane through a
    process that runs the trusted OpenCode 2 binary. The payload never chooses the slot.
    """
    try:
        native = signin_enabled()
        verified = await _native_hook_session(http_request, db) if native else None
        if native and verified is None:
            return {}
        provider = verified.provider if verified is not None else payload.get("provider")
        if provider != "opencode-cli":
            return {}
        from app.services import opencode_input_wait
        resolution = resolve_request_pane_detailed(http_request)
        pane = resolution.pane
        if pane is None or not opencode_version.member_gate_for_peer(pane, resolution.walked_pids).ready:
            return {}
        if verified is not None and (
            verified.bound_pane_pid != pane.pane_pid or verified.bound_pane_proc_start != pane.pane_proc_start
        ):
            return {}
        await opencode_input_wait.record(
            db, pane_pid=pane.pane_pid, pane_proc_start=pane.pane_proc_start,
            state=payload.get("state"), generation=payload.get("generation"))
    except Exception as exc:
        logger.warning("input-wait hook failed: %s", exc)
    return {}


_GUARD_ALLOW = {"guard": "allow"}
_GUARD_UNAVAILABLE = {"guard": "unavailable"}


@router.post("/hooks/pre-tool-use")
async def hook_pre_tool_use(
    http_request: Request,
    payload: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_db),
):
    """Refuse edit and state-changing Mail tools while the member has unread stop Mail (#930).

    The answer is one of three: `{"guard": "allow"}`, a PreToolUse deny, or
    `{"guard": "unavailable"}`, which the hook shows as a fixed warning and then allows. The
    member is the one whose slot owns the pane this loopback request came from, the same
    kernel-verified binding registration uses. A session key or a claimed slot alone never
    selects the member, because native hooks, MCP registration and this hook name sessions
    differently. The refusal names only the message id.
    """
    try:
        native = signin_enabled()
        verified = await _native_hook_session(http_request, db) if native else None
        provider = verified.provider if verified is not None else _hook_provider(payload)
        if provider == "antigravity-cli":
            # The agy hook shim denies ask_question itself, without waiting for this route (#736).
            # The #930 edit guard covers Claude Code only; extending it to agy is a separate decision.
            slot = verified.team_slot_id if verified is not None else _payload_int(payload, "team_slot_id")
            # Logged only where the shim denies: a team member with a positive slot id.
            if (
                (not native or verified is not None)
                and _hook_tool_name(payload) == "ask_question"
                and slot is not None and slot > 0
            ):
                _record_antigravity_question_denied(payload)
            return _GUARD_ALLOW
        claimed_slot = verified.team_slot_id if verified is not None else _payload_int(payload, "team_slot_id")
        if claimed_slot is None or not is_guarded_tool(payload.get("tool_name")):
            return _GUARD_ALLOW
        if native and verified is None:
            return _GUARD_UNAVAILABLE
        if verified is not None:
            member_id = verified.member_id
        else:
            pane = resolve_request_pane(http_request)
            binding = await agent_mail_service.resolve_pane_binding(db, pane) if pane is not None else None
            if binding is None or binding.slot_id != claimed_slot:
                return _GUARD_UNAVAILABLE
            member_id = await db.scalar(
                select(MailTeamMember.id)
                .where(MailTeamMember.team_slot_id == binding.slot_id)
                .order_by(MailTeamMember.id)
                .limit(1)
            )
        if member_id is None:
            # The slot has not registered with Agent Mail yet, so no Mail can be waiting for it.
            return _GUARD_ALLOW
        blocking = await agent_mail_service.blocking_unread_authority(db, member_id)
        if blocking is None:
            return _GUARD_ALLOW
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                f"unread stop or hold message {blocking.id}: read your inbox "
                "(synth_city_check_inbox) first"
            ),
        }}
    except Exception as exc:
        logger.warning("pre-tool-use hook failed: %s", exc)
        return _GUARD_UNAVAILABLE


@router.post("/hooks/post-tool-use")
async def hook_post_tool_use(
    http_request: Request,
    payload: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_db),
):
    try:
        activity = None
        tool_input = payload.get("tool_input") or {}
        file_path = tool_input.get("file_path")
        if file_path:
            activity = f"edited {os.path.basename(str(file_path))}"
        if signin_enabled():
            if _hook_provider(payload) == "opencode-cli":
                resolution = resolve_request_pane_detailed(http_request)
                pane = resolution.pane
                if pane is None or not opencode_version.member_gate_for_peer(pane, resolution.walked_pids).ready:
                    return {}
            else:
                pane = resolve_request_pane(http_request)
            target = await _native_hook_activity_target(db, pane, payload)
            if target is None:
                return {}
            pane, slot, _, _ = target
            await agent_mail_service.update_native_hook_session(db, *target, ended=False, activity=activity)
            mcp = await _bound_hook_mcp_session(db, pane, slot)
            if mcp is not None:
                await agent_mail_service.heartbeat_session(db, mcp.session_key, activity=activity)
            return {}
        session_key = _hook_session_key(payload)
        if session_key is None:
            return {}
        session = await agent_mail_service.heartbeat_session(db, session_key, activity=activity)
        if session is None:
            await _register_from_hook(db, payload, http_request)
            if activity:
                await agent_mail_service.heartbeat_session(db, session_key, activity=activity)
    except Exception as exc:
        logger.warning("post-tool-use hook failed: %s", exc)
    return {}


def _require_confirmed(body: dict[str, Any] | None) -> None:
    if not body or not body.get("confirmed"):
        raise HTTPException(status_code=400, detail='Pass {"confirmed": true} to mutate config')


@router.get("/install/status", response_model=AgentMailInstallStatus,
            dependencies=[Depends(require_mail_install_operator)])
async def install_status():
    return await agent_mail_install_service.get_install_status()


@router.post(
    "/install/claude-code/apply",
    response_model=AgentMailInstallStatus,
)
async def install_claude_code(
    body: dict[str, Any] | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
):
    _require_confirmed(body)
    return await agent_mail_install_service.apply_claude_code_install(db)


@router.post(
    "/install/claude-code/uninstall",
    response_model=AgentMailInstallStatus,
)
async def uninstall_claude_code(
    body: dict[str, Any] | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
):
    _require_confirmed(body)
    return await agent_mail_install_service.uninstall_claude_code(db)


@router.post(
    "/install/codex/apply",
    response_model=AgentMailInstallStatus,
)
async def install_codex(
    body: dict[str, Any] | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
):
    _require_confirmed(body)
    try:
        return await agent_mail_install_service.apply_codex_install(db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/install/codex/uninstall",
    response_model=AgentMailInstallStatus,
)
async def uninstall_codex(
    body: dict[str, Any] | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
):
    _require_confirmed(body)
    return await agent_mail_install_service.uninstall_codex(db)


@router.post(
    "/install/muse/apply",
    response_model=AgentMailInstallStatus,
)
async def install_muse(
    body: dict[str, Any] | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
):
    _require_confirmed(body)
    try:
        return await agent_mail_install_service.apply_muse_install(db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/install/muse/uninstall",
    response_model=AgentMailInstallStatus,
)
async def uninstall_muse(
    body: dict[str, Any] | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
):
    _require_confirmed(body)
    try:
        return await agent_mail_install_service.uninstall_muse(db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/install/antigravity/apply",
    response_model=AgentMailInstallStatus,
)
async def install_antigravity(
    body: dict[str, Any] | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
):
    _require_confirmed(body)
    try:
        return await agent_mail_install_service.apply_antigravity_install(db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/install/antigravity/uninstall",
    response_model=AgentMailInstallStatus,
)
async def uninstall_antigravity(
    body: dict[str, Any] | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
):
    _require_confirmed(body)
    try:
        return await agent_mail_install_service.uninstall_antigravity(db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/install/copilot/apply",
    response_model=AgentMailInstallStatus,
)
async def install_copilot(
    body: dict[str, Any] | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
):
    _require_confirmed(body)
    try:
        return await agent_mail_install_service.apply_copilot_install(db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/install/copilot/uninstall",
    response_model=AgentMailInstallStatus,
)
async def uninstall_copilot(
    body: dict[str, Any] | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
):
    _require_confirmed(body)
    return await agent_mail_install_service.uninstall_copilot(db)


@router.post(
    "/install/opencode/apply",
    response_model=AgentMailInstallStatus,
)
async def install_opencode(
    body: dict[str, Any] | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
):
    _require_confirmed(body)
    try:
        return await agent_mail_install_service.apply_opencode_install(db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/install/opencode/uninstall",
    response_model=AgentMailInstallStatus,
)
async def uninstall_opencode(
    body: dict[str, Any] | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
):
    _require_confirmed(body)
    return await agent_mail_install_service.uninstall_opencode(db)


@router.get("/install/snippets", response_model=AgentMailSnippets,
            dependencies=[Depends(require_mail_install_operator)])
async def install_snippets():
    return agent_mail_install_service.get_snippets()
