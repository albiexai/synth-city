"""Resolve user authority through the current credential sources."""

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Literal, cast

from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import enforce_director_access_path, operator_write_context, require_operator
from app.models.database import FactoryUser
from app.services import supervisor_caller
from app.services.request_locality import is_local_request
from app.services.user_bootstrap import bootstrap_user_id
from app.services.user_sessions import USER_SESSION_HEADER, SignInMethod, resolve_session_identity, signin_enabled


@dataclass(frozen=True)
class Principal:
    user_id: int
    role: Literal["admin", "member"]
    credential: Literal["emergency_key", "session", "supervisor_pane"]
    via: str
    is_bootstrap_operator: bool = field(default=False, compare=False, repr=False)
    session_id: int | None = None
    supervisor_actor_id: int | None = None
    # How the session was made. The credential of a local session is "session" too.
    sign_in_method: SignInMethod | None = None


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
    is_local = is_local_request(request)
    # Some refusals are recorded, and that commits. So the refused request must not renew the session first.
    resolved = await resolve_session_identity(db, token, datetime.now(timezone.utc), touch_local=is_local)
    if resolved is None:
        raise HTTPException(401, detail="user_session_invalid")
    if resolved.method == "local" and not is_local:
        raise HTTPException(401, detail="local_session_requires_local_request")
    user = resolved.user
    return Principal(user.id, cast(Literal["admin", "member"], user.role), "session", "api",
                     session_id=resolved.session_id, sign_in_method=resolved.method)


PRINCIPAL_SOURCES: list[PrincipalSource] = [operator_key_source, user_session_source]


async def validate_supplied_operator_key(operator_token: str | None) -> None:
    """Validate a supplied key before trying other enabled credentials."""
    if operator_token is None:
        return
    if not operator_token:
        raise HTTPException(401, detail="operator_token_invalid")
    await require_operator(operator_token)


async def resolve_principal(
    request: Request, db: AsyncSession, context: dict, *, source: str, preset_id: int | None = None,
) -> Principal:
    """Use the first applicable user credential after the existing Mail refusal."""
    if supervisor_caller.SESSION_HEADER in request.headers:
        if supervisor_caller.supervisor_route_key(request) not in supervisor_caller.SUPERVISOR_WRITES:
            raise HTTPException(403, detail="supervisor_route_not_allowed")
        caller = await supervisor_caller.resolve_supervisor_caller(request, db)
        if caller is None:
            raise HTTPException(403, detail="supervisor_pane_not_bound")
        role = await db.scalar(select(FactoryUser.role).where(
            FactoryUser.id == caller.owner_user_id, FactoryUser.removed_at.is_(None),
        ))
        if role not in {"admin", "member"}:
            raise HTTPException(403, detail="supervisor_pane_not_bound")
        return Principal(caller.owner_user_id, role, "supervisor_pane", "supervisor_pane",
                         supervisor_actor_id=caller.actor_id)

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
