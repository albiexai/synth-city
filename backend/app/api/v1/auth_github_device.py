"""Anonymous entry points for the configured GitHub device flow."""

import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth_sessions import UserIdentity, read_user_identity
from app.database import get_db
from app.services.github_device_signin import (
    DeviceProgress, SigninStartLimiter, check_device_start_rate_limit, poll_device_signin, start_device_signin,
)
from app.services.github_signin import SigninError
from app.services.user_sessions import DeviceClient, device_flow_enabled, required_signin

_NO_STORE = {"Cache-Control": "no-store"}
_DEVICE_START_MAX_BYTES = 1024
Database = Annotated[AsyncSession, Depends(get_db)]


def _require_device_flow(response: Response) -> None:
    if not device_flow_enabled():
        raise HTTPException(404, detail="signin_not_configured", headers=_NO_STORE)
    response.headers.update(_NO_STORE)


router = APIRouter(prefix="/auth/github/device", dependencies=[Depends(_require_device_flow)])
# #2280: GitHub asks for a poll every 5 seconds or more, about 12 a minute for one sign-in.
_poll_limiter = SigninStartLimiter(per_minute=30, per_hour=600)


def _refuse_remember(payload) -> None:
    """Only a browser session can be remembered. With the switch off, the field is ignored as in v4.6."""
    if required_signin() and isinstance(payload, dict) and "remember" in payload:
        raise HTTPException(422, detail="remember_browser_only", headers=_NO_STORE)


def _requested_control(payload) -> bool:
    """Whether this phone asks to control its owner's Supervisor. No other client may send the field."""
    if not isinstance(payload, dict) or "supervisor_control" not in payload:
        return False
    if payload.get("client") != "mobile":
        raise HTTPException(422, detail="supervisor_control_mobile_only", headers=_NO_STORE)
    if not isinstance(payload["supervisor_control"], bool):
        raise HTTPException(400, detail="github_state_invalid", headers=_NO_STORE)
    return payload["supervisor_control"]


class DeviceSession(BaseModel):
    session_token: str
    user: UserIdentity


@router.post("/start")
async def start(request: Request, db: Database) -> dict[str, str | int]:
    client: DeviceClient = "device"
    supervisor_control = False
    try:
        address = request.client.host if request.client is not None else ""
        check_device_start_rate_limit(address)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > _DEVICE_START_MAX_BYTES:
                raise HTTPException(413, detail="github_state_invalid", headers=_NO_STORE)
            body.extend(chunk)
        if body:
            # Keep malformed requests out of input-echoing validation responses.
            try:
                payload = json.loads(body)
            except (ValueError, RecursionError):
                payload = None
            _refuse_remember(payload)
            supervisor_control = _requested_control(payload)
            requested = payload.get("client", "device") if isinstance(payload, dict) else None
            if requested not in ("device", "mobile"):
                raise HTTPException(400, detail="github_state_invalid", headers=_NO_STORE)
            if requested == "mobile":
                client = "mobile"
        return await start_device_signin(db, client=client, supervisor_control=supervisor_control)
    except SigninError as error:
        raise HTTPException(error.status, detail=error.code, headers=_NO_STORE) from None


@router.post("/poll", responses={202: {"description": "GitHub authorization is still pending"}})
async def poll(request: Request, response: Response, db: Database) -> DeviceSession | dict[str, str | int]:
    try:
        _poll_limiter.acquire(request.client.host if request.client is not None else "")
    except SigninError as error:
        raise HTTPException(error.status, detail=error.code, headers=_NO_STORE) from None
    # Parse without FastAPI's input-echoing validation response.
    try:
        payload = await request.json()
    except ValueError:
        payload = None
    _refuse_remember(payload)
    handle = payload.get("handle") if isinstance(payload, dict) else None
    if not isinstance(handle, str):
        raise HTTPException(400, detail="github_state_invalid", headers=_NO_STORE)
    try:
        result = await poll_device_signin(db, handle, request.headers.get("user-agent"))
    except SigninError as error:
        raise HTTPException(error.status, detail=error.code, headers=_NO_STORE) from None
    if isinstance(result, DeviceProgress):
        response.status_code = 202
        if result.interval_seconds is not None:
            return {"status": result.status, "interval_seconds": result.interval_seconds}
        return {"status": result.status}

    session_token, user = result
    return DeviceSession(session_token=session_token, user=await read_user_identity(db, user))
