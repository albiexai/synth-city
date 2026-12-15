"""User and team Director API for Step 1."""

from collections.abc import Awaitable
from datetime import datetime
from typing import Annotated, Literal, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth_sessions import require_signin_configured
from app.api.v1.deps import authorize_admin, require_admin, route_principal
from app.database import get_db
from app.models.database import FactoryUser
from app.services import team_directors_service as users
from app.services.supervisor_sessions import service as supervisor_sessions
from app.services.github_client import GithubUserProfile
from app.services.github_signin import SigninError, lookup_github_login
from app.services.principal import Principal
from app.services.user_sessions import USER_SESSION_HEADER, signin_enabled

router = APIRouter()
Role = Literal["admin", "member"]
NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
UserPrincipal = Annotated[Principal, Depends(route_principal)]
Database = Annotated[AsyncSession, Depends(get_db)]
PathId = Annotated[int, Path(ge=1, le=2**63 - 1)]
T = TypeVar("T")


class GithubClaim(BaseModel):
    github_login: NonEmptyText
    github_user_id: int | None = Field(default=None, strict=True, ge=1, le=2**63 - 1)


class UserCreate(GithubClaim):
    display_name: NonEmptyText | None = None
    role: Role


class UserUpdate(BaseModel):
    role: Role | None = None
    display_name: NonEmptyText | None = None


class UserRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    github_login: str | None
    display_name: str
    role: Role
    is_bootstrap: bool


class UserProfileRead(UserRead):
    github_user_id: int | None
    github_avatar_url: str | None
    removed_at: datetime | None
    last_signed_in_at: datetime | None


class UserDirectoryRead(UserProfileRead):
    directed_preset_ids: list[int]


class BootstrapClaimRead(BaseModel):
    github_login: str
    github_user_id: int | None
    avatar_url: str | None


class DirectorCreate(BaseModel):
    user_id: int = Field(ge=1, le=2**63 - 1)


class DirectorRead(BaseModel):
    user_id: int
    display_name: str
    added_at: datetime
    added_by_user_id: int | None


class DirectorsRead(BaseModel):
    created_by_user_id: int | None
    directors: list[DirectorRead]


async def _apply(operation: Awaitable[T]) -> T:
    try:
        return await operation
    except users.UserPolicyError as exc:
        raise HTTPException(exc.status, detail=exc.detail) from exc


def _user_profile(user: FactoryUser, *, admin: bool) -> UserProfileRead:
    view = UserProfileRead.model_validate(user)
    if not admin:
        view.last_signed_in_at = None
    return view


async def _can_read_last_signin(request: Request, db: AsyncSession) -> bool:
    if "x-synth-city-session-token" in request.headers or not (
        "x-synth-city-operator-token" in request.headers
        or (signin_enabled() and USER_SESSION_HEADER in request.headers)
    ):
        return False
    try:
        await authorize_admin(request, db)
    except HTTPException:
        return False
    return True


async def _lookup_login(login: str, expected_id: int | None = None) -> GithubUserProfile:
    try:
        return await lookup_github_login(login, expected_id)
    except SigninError as exc:
        raise HTTPException(exc.status, detail=exc.code) from None


async def _resolve_claim(payload: GithubClaim, *, enabled: bool) -> GithubUserProfile | None:
    if not enabled:
        return None
    if payload.github_user_id is None:
        raise HTTPException(422, detail="github_user_id_required")
    return await _lookup_login(payload.github_login, payload.github_user_id)


@router.get("/users", response_model=list[UserDirectoryRead])
async def list_users(request: Request, response: Response, db: Database):
    response.headers["Cache-Control"] = "no-store"
    admin = await _can_read_last_signin(request, db)
    assignments = await users.list_directed_preset_ids_by_user(db)
    return [
        UserDirectoryRead(
            **_user_profile(user, admin=admin).model_dump(),
            directed_preset_ids=assignments.get(user.id, []),
        )
        for user in await users.list_users(db)
    ]


@router.get("/users/github/{login}", dependencies=[Depends(require_signin_configured), Depends(require_admin())])
async def preview_github_user(login: NonEmptyText) -> GithubUserProfile:
    return await _lookup_login(login)


@router.post("/users", response_model=UserProfileRead, status_code=201)
async def create_user(payload: UserCreate, principal: UserPrincipal, db: Database):
    enabled = signin_enabled()
    if not enabled and payload.display_name is None:
        raise HTTPException(422, detail="display_name_required")
    profile = await _resolve_claim(payload, enabled=enabled)
    login = profile.login if profile else payload.github_login
    display_name = payload.display_name or (profile.name if profile else None) or login
    user = await _apply(users.create_user(
        db, principal, github_login=login, display_name=display_name, role=payload.role, profile=profile,
    ))
    return _user_profile(user, admin=True)


def _require_emergency_key(principal: Principal) -> None:
    if principal.credential != "emergency_key":
        raise HTTPException(403, detail="emergency_key_required")


@router.post("/users/bootstrap/claim", response_model=BootstrapClaimRead)
async def claim_bootstrap(payload: GithubClaim, principal: UserPrincipal, db: Database):
    _require_emergency_key(principal)
    profile = await _resolve_claim(payload, enabled=signin_enabled())
    login = profile.login if profile else payload.github_login
    user = await _apply(users.claim_bootstrap(db, principal, login, profile))
    return BootstrapClaimRead(github_login=login, github_user_id=user.github_user_id, avatar_url=user.github_avatar_url)


@router.delete("/users/bootstrap/claim", status_code=204)
async def unclaim_bootstrap(principal: UserPrincipal, db: Database):
    _require_emergency_key(principal)
    await _apply(users.unclaim_bootstrap(db, principal))


@router.patch("/users/{user_id}", response_model=UserRead)
async def update_user(user_id: PathId, payload: UserUpdate, principal: UserPrincipal, db: Database):
    return await _apply(users.update_user(
        db, principal, user_id, role=payload.role, display_name=payload.display_name,
    ))


@router.delete("/users/{user_id}", status_code=204)
async def remove_user(user_id: PathId, principal: UserPrincipal, db: Database):
    await _apply(users.remove_user(db, principal, user_id))
    await db.commit()
    await supervisor_sessions.stop_owned_sessions(db, user_id)


@router.get("/agent-teams/presets/{preset_id}/directors", response_model=DirectorsRead)
async def list_team_directors(preset_id: PathId, db: Database):
    return await _apply(users.list_directors(db, preset_id))


@router.post("/agent-teams/presets/{preset_id}/directors", response_model=DirectorRead, status_code=201)
async def add_team_director(preset_id: PathId, payload: DirectorCreate, principal: UserPrincipal, db: Database):
    return await _apply(users.add_director(db, principal, preset_id, payload.user_id))


@router.delete("/agent-teams/presets/{preset_id}/directors/{user_id}", status_code=204)
async def remove_team_director(preset_id: PathId, user_id: PathId, principal: UserPrincipal, db: Database):
    await _apply(users.remove_director(db, principal, preset_id, user_id))
