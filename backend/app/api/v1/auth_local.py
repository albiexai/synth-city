"""The anonymous entry point of local sign-in: redeem a one-time code on the factory's own computer."""

import json
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth_github import WebSession
from app.api.v1.auth_sessions import read_user_identity
from app.database import get_db
from app.services.github_signin import SigninError
from app.services.local_signin import redeem_local_code
from app.services.request_locality import is_local_request
from app.services.user_sessions import required_signin

_NO_STORE = {"Cache-Control": "no-store"}
_MAX_BYTES = 1024


def _require_local_signin(request: Request, response: Response) -> None:
    """Decide before the body is read. GitHub settings do not matter here."""
    if not required_signin():
        raise HTTPException(404, detail="signin_not_configured", headers=_NO_STORE)
    if not is_local_request(request):
        raise HTTPException(403, detail="local_signin_requires_local_request", headers=_NO_STORE)
    response.headers.update(_NO_STORE)


router = APIRouter(prefix="/auth/local", dependencies=[Depends(_require_local_signin)])


async def _complete_fields(request: Request) -> tuple[str, Literal["browser", "device"], bool]:
    """Parse by hand: FastAPI's validation error would repeat the code."""
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_BYTES:
            raise SigninError(400, "local_code_invalid")
        body.extend(chunk)
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        raise SigninError(400, "local_code_invalid") from None
    if not isinstance(payload, dict):
        raise SigninError(400, "local_code_invalid")
    code, client, remember = payload.get("code"), payload.get("client"), payload.get("remember", False)
    if not isinstance(code, str) or client not in ("browser", "device"):
        raise SigninError(400, "local_code_invalid")
    if client == "device" and remember is not False:
        raise SigninError(422, "remember_browser_only")
    # Only a real true ticks the box, so a malformed value never makes a session longer.
    return code, client, remember is True


@router.post("/complete")
async def complete(request: Request, db: Annotated[AsyncSession, Depends(get_db)]) -> WebSession:
    # No rate limit: all callers share one address, so it would let any of them block the right code.
    # A refusal is not audited: it is anonymous and could fill the audit.
    try:
        code, client, remember = await _complete_fields(request)
        session_token, user = await redeem_local_code(
            db, code, client, remember, request.headers.get("user-agent"),
        )
    except SigninError as exc:
        raise HTTPException(exc.status, detail=exc.code, headers=_NO_STORE) from None
    return WebSession(session_token=session_token, user=await read_user_identity(db, user))
