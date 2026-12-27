"""Current-user identity and session management."""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from pydantic import UUID4, BaseModel, ConfigDict, model_serializer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import require_route_authority, route_principal
from app.config import settings
from app.database import get_db
from app.models.database import FactoryUser, UserSession
from app.services.instance_identity import configured_factory_name, read_factory_instance_id
from app.services.principal import Principal
from app.services.request_locality import is_local_request
from app.services.team_directors_service import UserPolicyError, list_directed_preset_ids, sign_out_everywhere
from app.services.user_sessions import (
    USER_SESSION_HEADER, SessionClient, SignInMethod, device_flow_enabled, github_signin_available, required_signin,
    resolve_mobile_session_identity, revoke_session, signin_enabled,
)

router = APIRouter(prefix="/auth")
Database = Annotated[AsyncSession, Depends(get_db)]
UserPrincipal = Annotated[Principal, Depends(route_principal)]
SessionId = Annotated[int, Path(alias="id", ge=1, le=2**63 - 1)]


def require_signin_configured(response: Response) -> None:
    if not signin_enabled():
        raise HTTPException(404, detail="signin_not_configured")
    response.headers["Cache-Control"] = "no-store"


def require_github_signin(response: Response) -> None:
    if not github_signin_available():
        raise HTTPException(404, detail="signin_not_configured")
    response.headers["Cache-Control"] = "no-store"


def require_v47_signin(response: Response) -> None:
    if not required_signin():
        raise HTTPException(404, detail="signin_not_configured", headers={"Cache-Control": "no-store"})
    response.headers["Cache-Control"] = "no-store"


protected = APIRouter(dependencies=[Depends(require_signin_configured), Depends(require_route_authority)])
v47_protected = APIRouter(dependencies=[Depends(require_v47_signin), Depends(require_route_authority)])


class UserIdentity(BaseModel):
    user_id: int
    github_login: str | None
    display_name: str
    role: Literal["admin", "member"]
    credential: Literal["emergency_key", "session"]
    directed_preset_ids: list[int] | Literal["all"]
    github_avatar_url: str | None


class AuthenticatedFactoryIdentity(UserIdentity):
    instance_id: UUID4
    factory_name: str | None
    # #2402: signed-in clients compare their version with this one; the public /health omits it with sign-in on.
    controller_version: str
    # Whether this request's own phone session may control its user's Supervisor. False for every other credential.
    supervisor_control: bool
    # Only for a session, and left out while SIGNIN_REQUIRED is off.
    sign_in_method: SignInMethod | None = None

    @model_serializer(mode="wrap")
    def _leave_out_no_method(self, handler):
        answer = handler(self)
        if self.sign_in_method is None:
            del answer["sign_in_method"]
        return answer


class AuthStatus(BaseModel):
    signin_enabled: bool
    device_flow_enabled: bool
    instance_id: UUID4
    # Left out while SIGNIN_REQUIRED is off.
    github_signin_available: bool | None = None
    remembered_sessions: bool | None = None
    # Whether this request may redeem a one-time code: it comes from the factory's own computer.
    local_signin_available: bool | None = None


async def read_user_identity(
    db: AsyncSession, user: FactoryUser, credential: Literal["emergency_key", "session"] = "session",
) -> UserIdentity:
    emergency = credential == "emergency_key"
    return UserIdentity(
        user_id=user.id, github_login=user.github_login, display_name=user.display_name,
        role="admin" if emergency else user.role, credential=credential,
        directed_preset_ids="all" if emergency else await list_directed_preset_ids(db, user.id),
        github_avatar_url=user.github_avatar_url,
    )


class SessionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    client: SessionClient
    created_at: datetime
    last_used_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    user_agent: str | None
    sign_in_method: SignInMethod
    remembered: bool

    @model_serializer(mode="wrap")
    def _as_v46_with_the_switch_off(self, handler):
        row = handler(self)
        if not required_signin():
            del row["sign_in_method"], row["remembered"]
        return row


@router.get("/status", response_model_exclude_none=True)
async def auth_status(request: Request, response: Response, db: Database) -> AuthStatus:
    if required_signin():
        response.headers["Cache-Control"] = "no-store"  # The answer depends on the caller.
    return AuthStatus(
        signin_enabled=signin_enabled(),
        device_flow_enabled=device_flow_enabled(),
        instance_id=await read_factory_instance_id(db),
        github_signin_available=github_signin_available() if required_signin() else None,
        remembered_sessions=True if required_signin() else None,
        local_signin_available=is_local_request(request) if required_signin() else None,
    )


@protected.get("/me", response_model=AuthenticatedFactoryIdentity)
async def auth_me(principal: UserPrincipal, db: Database) -> AuthenticatedFactoryIdentity:
    user = await db.get(FactoryUser, principal.user_id)
    if user is None:
        raise HTTPException(401, detail="user_session_invalid")
    identity = await read_user_identity(db, user, principal.credential)
    supervisor_control = await db.scalar(
        select(UserSession.supervisor_control).where(UserSession.id == principal.session_id)
    )
    return AuthenticatedFactoryIdentity(
        **identity.model_dump(),
        instance_id=await read_factory_instance_id(db),
        factory_name=configured_factory_name(),
        controller_version=settings.app_version,
        supervisor_control=bool(supervisor_control),
        sign_in_method=principal.sign_in_method if required_signin() else None,
    )


@protected.post("/sign-out", status_code=204)
async def sign_out(request: Request, principal: UserPrincipal, db: Database):
    if principal.session_id is not None:
        await revoke_session(db, principal.session_id, owner_id=principal.user_id)
    else:
        # A supplied operator key can take precedence over the mobile credential.
        mobile = await resolve_mobile_session_identity(db, request.headers.get(USER_SESSION_HEADER, ""))
        if mobile is not None:
            await revoke_session(db, mobile.session_id, owner_id=mobile.user.id)
    # get_db commits only after the answer is sent. An ended session must be saved as ended before that (#2969).
    await db.commit()


class SignedOutEverywhere(BaseModel):
    ended_sessions: int


@v47_protected.post("/sign-out-everywhere")
async def sign_out_of_everything(principal: UserPrincipal, db: Database) -> SignedOutEverywhere:
    """End every session, browser Mail credential and live terminal of the caller's own user."""
    try:
        return SignedOutEverywhere(ended_sessions=await sign_out_everywhere(db, principal))
    except UserPolicyError as exc:
        raise HTTPException(exc.status, detail=exc.detail, headers={"Cache-Control": "no-store"}) from exc


@protected.get("/sessions", response_model=list[SessionRead])
async def list_sessions(principal: UserPrincipal, db: Database):
    rows = await db.scalars(
        select(UserSession).where(UserSession.user_id == principal.user_id).order_by(UserSession.id.desc())
    )
    return rows.all()


@protected.delete("/sessions/{id}", status_code=204)
async def delete_session(session_id: SessionId, principal: UserPrincipal, db: Database):
    owner_id = None if principal.role == "admin" else principal.user_id
    if await revoke_session(db, session_id, owner_id=owner_id):
        await db.commit()
        return
    if owner_id is not None:
        raise HTTPException(403, detail="user_session_revoke_forbidden")
    raise HTTPException(404, detail="user_session_not_found")


router.include_router(protected)
router.include_router(v47_protected)
