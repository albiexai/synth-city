"""What a managed Supervisor sends to its owner's chat and claims from it, from its own pane (v4.7, #2752, #2754)."""
from datetime import datetime
from typing import Annotated, get_args

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.quiet_json import INVALID, read_quiet_json
from app.database import get_db
from app.services.conversation import limits
from app.services.conversation.claims import Claim, ClaimRefused, claim
from app.services.conversation.replies import Reply, ReplyKind, ReplyRefused, ReplyState, send_reply
from app.services.supervisor_caller import OTHER_CREDENTIALS, SupervisorCaller, resolve_supervisor_caller

_NO_STORE = {"Cache-Control": "no-store"}
# JSON writes a character in at most 12 bytes. The rest is for the short fields and the names.
_REPLY_MAX_BYTES = 12 * (limits.REPLY_MAX_CHARS + limits.ACTION_MAX_CHARS + limits.TARGET_MAX_CHARS) + 1024
_REPLY_FIELDS = {"body": str, "kind": str, "idempotency_key": str, "reference": str | None, "action": str | None,
                 "target": str | None}
_STATUS = {
    INVALID: 400,
    "supervisor_pane_not_bound": 403,
    "conversation_reference_missing": 404, "conversation_confirmation_missing": 404,
    "conversation_reference_required": 422, "conversation_reference_not_allowed": 422,
    "conversation_body_empty": 422, "conversation_body_too_long": 422, "conversation_key_invalid": 422,
    "conversation_action_invalid": 422, "conversation_target_invalid": 422,
    "conversation_unprompted_limit": 429,
}  # every other ReplyRefused or ClaimRefused is a 409


def _no_store(response: Response) -> None:
    response.headers.update(_NO_STORE)


router = APIRouter(dependencies=[Depends(_no_store)])
Database = Annotated[AsyncSession, Depends(get_db)]


async def require_replying_supervisor(request: Request, db: Database) -> SupervisorCaller:
    """The table has these routes as inline, so each one must have this check. No other credential passes."""
    caller = await resolve_supervisor_caller(request, db)
    if caller is None:
        # As on every other route of the app, nobody at all gets 401.
        status, code = (403, "supervisor_session_required") if any(
            header in request.headers for header in OTHER_CREDENTIALS) else (401, "signin_required")
        raise HTTPException(status, detail=code, headers=_NO_STORE)
    if not caller.teams:
        raise HTTPException(403, detail="supervisor_team_not_acting", headers=_NO_STORE)
    return caller


ReplyingSupervisor = Annotated[SupervisorCaller, Depends(require_replying_supervisor)]


@router.post("/replies")
async def reply_to_owner(caller: ReplyingSupervisor, request: Request, db: Database) -> ReplyState:
    """Send a reply once, or read the state of the reply that the same key sent before."""
    fields = await read_quiet_json(request, max_bytes=_REPLY_MAX_BYTES, fields=_REPLY_FIELDS)
    if fields["kind"] not in get_args(ReplyKind):
        raise HTTPException(400, detail=INVALID, headers=_NO_STORE)
    try:
        return await send_reply(db, caller, Reply(**fields), now=datetime.utcnow())
    except ReplyRefused as refusal:
        code, wait = refusal.code, refusal.retry_after_seconds
        detail = code if wait is None else {"code": code, "retry_after_seconds": wait}
        raise HTTPException(_STATUS.get(code, 409), detail=detail, headers=_NO_STORE) from None


@router.post("/confirmations/{reference}/claim")
async def claim_confirmation(reference: str, caller: ReplyingSupervisor, db: Database) -> Claim:
    """Take the owner's "yes" once. Every refusal means that the Supervisor must not act."""
    try:
        claimed = await claim(db, caller, reference, clock=datetime.utcnow)
    except ClaimRefused as refusal:
        code = str(refusal)
        raise HTTPException(_STATUS.get(code, 409), detail=code, headers=_NO_STORE) from None
    # Before the answer: the Supervisor must not act on a claim that is not stored.
    await db.commit()
    return claimed
