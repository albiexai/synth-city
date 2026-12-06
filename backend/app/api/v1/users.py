"""User and team Director API for Step 1."""

from collections.abc import Awaitable
from datetime import datetime
from typing import Annotated, Literal, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import route_principal
from app.database import get_db
from app.services import team_directors_service as users
from app.services.principal import Principal

router = APIRouter()
Role = Literal["admin", "member"]
NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
UserPrincipal = Annotated[Principal, Depends(route_principal)]
Database = Annotated[AsyncSession, Depends(get_db)]
PathId = Annotated[int, Path(ge=1, le=2**63 - 1)]
T = TypeVar("T")


class UserCreate(BaseModel):
    github_login: NonEmptyText
    display_name: NonEmptyText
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


@router.get("/users", response_model=list[UserRead])
async def list_users(db: Database):
    return await users.list_users(db)


@router.post("/users", response_model=UserRead, status_code=201)
async def create_user(payload: UserCreate, principal: UserPrincipal, db: Database):
    return await _apply(users.create_user(
        db, principal, github_login=payload.github_login, display_name=payload.display_name, role=payload.role,
    ))


@router.patch("/users/{user_id}", response_model=UserRead)
async def update_user(user_id: PathId, payload: UserUpdate, principal: UserPrincipal, db: Database):
    return await _apply(users.update_user(
        db, principal, user_id, role=payload.role, display_name=payload.display_name,
    ))


@router.delete("/users/{user_id}", status_code=204)
async def remove_user(user_id: PathId, principal: UserPrincipal, db: Database):
    await _apply(users.remove_user(db, principal, user_id))


@router.get("/agent-teams/presets/{preset_id}/directors", response_model=DirectorsRead)
async def list_team_directors(preset_id: PathId, db: Database):
    return await _apply(users.list_directors(db, preset_id))


@router.post("/agent-teams/presets/{preset_id}/directors", response_model=DirectorRead, status_code=201)
async def add_team_director(preset_id: PathId, payload: DirectorCreate, principal: UserPrincipal, db: Database):
    return await _apply(users.add_director(db, principal, preset_id, payload.user_id))


@router.delete("/agent-teams/presets/{preset_id}/directors/{user_id}", status_code=204)
async def remove_team_director(preset_id: PathId, user_id: PathId, principal: UserPrincipal, db: Database):
    await _apply(users.remove_director(db, principal, preset_id, user_id))
