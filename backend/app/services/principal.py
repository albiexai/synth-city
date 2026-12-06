"""Resolve user authority through the current credential sources."""

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Literal

from fastapi import HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import enforce_director_access_path, operator_write_context, require_operator
from app.services.user_bootstrap import bootstrap_user_id


@dataclass(frozen=True)
class Principal:
    user_id: int
    role: Literal["admin", "member"]
    credential: Literal["emergency_key"]
    via: str
    is_bootstrap_operator: bool = field(default=False, compare=False, repr=False)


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


PRINCIPAL_SOURCES: list[PrincipalSource] = [operator_key_source]


async def resolve_principal(
    request: Request, db: AsyncSession, context: dict, *, source: str, preset_id: int | None = None,
) -> Principal:
    """Use the first applicable user credential after the existing Mail refusal."""
    via = context["via"]
    operator_token = request.headers.get(_OPERATOR_HEADER)
    if via == "mail_tool":
        await enforce_director_access_path(db, context, operator_token=operator_token, source=source, preset_id=preset_id)

    for credential_source in PRINCIPAL_SOURCES:
        principal = await credential_source(request, db)
        if principal is not None:
            return replace(principal, via=via)

    await require_operator(operator_token)
    raise RuntimeError("The configured principal sources did not resolve the valid operator key")
