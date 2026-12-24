"""Anonymous entry points for the configured GitHub web flow."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth_sessions import UserIdentity, read_user_identity, require_github_signin
from app.database import get_db
from app.services.factory_audit_service import record_observation
from app.services.github_device_signin import SigninStartLimiter
from app.services.github_signin import (
    SigninError, complete_signin, consume_web_state, exchange_web_code, start_web_signin, verify_web_state,
)

router = APIRouter(prefix="/auth/github/web", dependencies=[Depends(require_github_signin)])
_start_limiter = SigninStartLimiter()
_complete_limiter = SigninStartLimiter()


def _address(request: Request) -> str:
    return request.client.host if request.client is not None else ""


class WebStart(BaseModel):
    nonce: str
    code_challenge: str
    select_account: bool = False


class WebSession(BaseModel):
    session_token: str
    user: UserIdentity


@router.post("/start")
async def start(payload: WebStart, request: Request) -> dict[str, str]:
    try:
        _start_limiter.acquire(_address(request))
        return start_web_signin(payload.nonce, payload.code_challenge, payload.select_account)
    except SigninError as exc:
        raise HTTPException(exc.status, detail=exc.code) from None


async def _complete_fields(request: Request) -> tuple[str, str, str, bool]:
    # Keep malformed bodies out of FastAPI's input-echoing validation response.
    try:
        payload = await request.json()
    except ValueError:
        raise SigninError(400, "github_code_invalid") from None
    code = payload.get("code") if isinstance(payload, dict) else None
    if not isinstance(code, str) or not code.strip() or len(code) > 4096:
        raise SigninError(400, "github_code_invalid")
    state, verifier = payload.get("state"), payload.get("code_verifier")
    if not isinstance(state, str) or not isinstance(verifier, str):
        raise SigninError(400, "github_state_invalid")
    # Only a real true ticks the box, so a malformed value never makes a session longer.
    return code, state, verifier, payload.get("remember") is True


@router.post("/complete")
async def complete(request: Request, db: Annotated[AsyncSession, Depends(get_db)]) -> WebSession:
    # #2280: limit the address before any work, and audit only a request whose state is valid and unused.
    try:
        _complete_limiter.acquire(_address(request))
        code, state, verifier, remember = await _complete_fields(request)
        await consume_web_state(db, state, verify_web_state(state, verifier))
    except SigninError as exc:
        raise HTTPException(exc.status, detail=exc.code) from None
    try:
        github_access_token = await exchange_web_code(code, verifier)
        session_token, user = await complete_signin(
            db, github_access_token, "browser", request.headers.get("user-agent"), remember=remember,
        )
    except SigninError as exc:
        await db.rollback()
        reason = f"{exc.code}: {exc.github_error}" if exc.github_error else exc.code
        await record_observation(
            db, event_kind="user_signin", source="github_signin", occurred_at=datetime.now(UTC),
            actor={"actor_kind": "anonymous", "via": "api"},
            action_outcome="rejected", sanitized_reason=reason,
        )
        raise HTTPException(exc.status, detail=exc.code) from None
    answer = WebSession(session_token=session_token, user=await read_user_identity(db, user))
    # Save the session before the client gets its token: get_db commits only after the answer is sent.
    await db.commit()
    return answer
