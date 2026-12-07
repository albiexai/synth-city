"""Resolve user authority through the current credential sources."""

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Literal, cast

from fastapi import HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import enforce_director_access_path, operator_write_context, require_operator
from app.services.user_bootstrap import bootstrap_user_id
from app.services.user_sessions import USER_SESSION_HEADER, resolve_session_identity, signin_enabled


@dataclass(frozen=True)
class Principal:
    user_id: int
    role: Literal["admin", "member"]
    credential: Literal["emergency_key", "session"]
    via: str
    is_bootstrap_operator: bool = field(default=False, compare=False, repr=False)
    session_id: int | None = None


current_principal: ContextVar[Principal | None] = ContextVar("current_principal", default=None)


PrincipalSource = Callable[[Request, AsyncSession], Awaitable[Principal | None]]
_OPERATOR_HEADER = "x-synth-city-operator-token"


async def operator_key_source(request: Request, db: AsyncSession) -> Principal | None:
    token = request.headers.get(_OPERATOR_HEADER)
    try:
        await require_operator(token)
    except HTTPException:
        return None
    context = await operator_write_context(origin=request.headers.get("origin"), x_synth_city_session_token=None, db=db)
    return Principal(await bootstrap_user_id(db), "admin", "emergency_key", context["via"],
                     is_bootstrap_operator=True)


async def user_session_source(request: Request, db: AsyncSession) -> Principal | None:
    token = request.headers.get(USER_SESSION_HEADER)
    if token is None or not signin_enabled():
        return None
    resolved = await resolve_session_identity(db, token, datetime.now(timezone.utc))
    if resolved is None:
        raise HTTPException(401, detail="user_session_invalid")
    user, session_id = resolved
    return Principal(user.id, cast(Literal["admin", "member"], user.role), "session", "api", session_id=session_id)


PRINCIPAL_SOURCES: list[PrincipalSource] = [operator_key_source, user_session_source]


async def validate_supplied_operator_key(operator_token: str | None) -> None:
    """Validate a key sent alongside an enabled user-session credential."""
    if operator_token is None:
        return
    if not operator_token:
        raise HTTPException(401, detail="operator_token_invalid")
    await require_operator(operator_token)


async def resolve_principal(
    request: Request, db: AsyncSession, context: dict, *, source: str, preset_id: int | None = None,
) -> Principal:
    """Use the first applicable user credential after the existing Mail refusal."""
    via = context["via"]
    operator_token = request.headers.get(_OPERATOR_HEADER)
    session_supplied = USER_SESSION_HEADER in request.headers and signin_enabled()
    if session_supplied:
        await validate_supplied_operator_key(operator_token)

    if via == "mail_tool":
        session_user = None
        if session_supplied:
            try:
                session_user = await user_session_source(request, db)
            except HTTPException:
                # The Mail refusal still applies without an attributable user.
                pass
        await enforce_director_access_path(
            db, context, operator_token=operator_token, source=source, preset_id=preset_id, session_user=session_user,
        )

    for credential_source in PRINCIPAL_SOURCES:
        principal = await credential_source(request, db)
        if principal is not None:
            return replace(principal, via=via)

    if operator_token is None and signin_enabled():
        raise HTTPException(401, detail="signin_required")
    await require_operator(operator_token)
    raise RuntimeError("The configured principal sources did not resolve the valid operator key")
