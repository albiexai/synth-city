"""Admin access to the factory's maintainer."""

from collections.abc import Awaitable
from typing import Annotated, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Path, Response
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import route_principal
from app.database import get_db
from app.models.database import FactoryMaintainer
from app.models.factory_schemas import Timestamp
from app.services import factory_maintainer as maintainers
from app.services.principal import Principal
from app.services.team_directors_service import UserPolicyError

router = APIRouter()
AdminPrincipal = Annotated[Principal, Depends(route_principal)]
Database = Annotated[AsyncSession, Depends(get_db)]
PathId = Annotated[int, Path(ge=1, le=2**31 - 1)]
T = TypeVar("T")


class MaintainerCreate(BaseModel):
    display_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class MaintainerRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    display_name: str
    created_at: Timestamp
    token_issued_at: Timestamp
    expires_at: Timestamp
    last_used_at: Timestamp | None


class MaintainerTokenRead(MaintainerRead):
    """The only answer with the token. Nobody can read it again."""

    token: str


class CurrentMaintainerRead(BaseModel):
    maintainer: MaintainerRead | None


async def _apply(db: AsyncSession, change: Awaitable[T]) -> T:
    try:
        result = await change
    except UserPolicyError as exc:
        raise HTTPException(exc.status, detail=exc.detail) from exc
    await db.commit()
    return result


def _with_token(response: Response, issued: tuple[FactoryMaintainer, str]) -> MaintainerTokenRead:
    response.headers["Cache-Control"] = "no-store"
    maintainer, token = issued
    return MaintainerTokenRead(**MaintainerRead.model_validate(maintainer).model_dump(), token=token)


@router.get("/maintainer", response_model=CurrentMaintainerRead)
async def get_maintainer(db: Database):
    return {"maintainer": await maintainers.active_maintainer(db)}


@router.post("/maintainer", response_model=MaintainerTokenRead, status_code=201)
async def register_maintainer(payload: MaintainerCreate, response: Response, principal: AdminPrincipal, db: Database):
    return _with_token(response, await _apply(
        db, maintainers.register_maintainer(db, principal, payload.display_name)))


@router.post("/maintainer/{maintainer_id}/renew", response_model=MaintainerTokenRead)
async def renew_maintainer_token(maintainer_id: PathId, response: Response, principal: AdminPrincipal, db: Database):
    return _with_token(response, await _apply(db, maintainers.renew_maintainer_token(db, principal, maintainer_id)))


@router.post("/maintainer/{maintainer_id}/end", status_code=204)
async def end_maintainer(maintainer_id: PathId, principal: AdminPrincipal, db: Database):
    await _apply(db, maintainers.end_maintainer(db, principal, maintainer_id))
