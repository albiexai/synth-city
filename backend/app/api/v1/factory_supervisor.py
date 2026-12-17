"""Admin access to the factory Supervisor registration."""

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import route_principal
from app.api.v1.read_authority import require_user_or_legacy_operator
from app.database import get_db
from app.services.factory_supervisor import bind_factory_supervisor, read_factory_supervisor
from app.services.team_directors_service import UserPolicyError

router = APIRouter()


class FactorySupervisorUpdate(BaseModel):
    actor_id: int | None = Field(ge=1, le=2**31 - 1, strict=True)
    expected_binding_version: int = Field(ge=0, le=2**31 - 1, strict=True)


@router.get("/supervisor", dependencies=[Depends(require_user_or_legacy_operator)])
async def get_factory_supervisor(db: AsyncSession = Depends(get_db)):
    return await read_factory_supervisor(db)


@router.put("/supervisor")
async def put_factory_supervisor(payload: FactorySupervisorUpdate, request: Request,
                                 db: AsyncSession = Depends(get_db)):
    principal = route_principal(request)
    if principal.credential == "session":
        # Release the session touch before taking the policy lock.
        await db.commit()
    try:
        return await bind_factory_supervisor(db, **payload.model_dump(), principal=principal)
    except UserPolicyError as exc:
        raise HTTPException(exc.status, detail=exc.detail) from exc
