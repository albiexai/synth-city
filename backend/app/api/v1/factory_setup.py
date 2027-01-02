"""Admin-session routes for the one-step factory setup."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import route_authority_identity
from app.api.v1.read_authority import read_identity
from app.database import get_db
from app.services.factory_setup import runner
from app.services.factory_setup.contracts import (
    PlanHash,
    SetupId,
    SetupModel,
    SetupRequest,
)

router = APIRouter(prefix="/factory/setups", tags=["Factory"])


class StartSetup(SetupModel):
    request: SetupRequest
    plan_hash: PlanHash


@router.post("/preview")
async def preview(request: Request, payload: SetupRequest, db: Annotated[AsyncSession, Depends(get_db)]):
    try:
        principal = await runner.require_admin_session(db, route_authority_identity(request))
        return await runner.setup_runner.preview(db, payload, principal)
    except runner.SetupRunError as exc:
        raise HTTPException(exc.status, detail=exc.code) from None


@router.post("", status_code=202)
async def start(request: Request, payload: StartSetup, db: Annotated[AsyncSession, Depends(get_db)]):
    try:
        principal = await runner.require_admin_session(db, route_authority_identity(request))
        return await runner.setup_runner.start(db, payload.request, payload.plan_hash, principal)
    except runner.SetupRunError as exc:
        raise HTTPException(exc.status, detail=exc.code) from None


@router.get("/{setup_id}")
async def state(request: Request, setup_id: SetupId, db: Annotated[AsyncSession, Depends(get_db)]):
    try:
        principal = await runner.require_admin_session(db, read_identity(request))
        return await runner.setup_runner.state(db, setup_id, principal.user_id)
    except runner.SetupRunError as exc:
        raise HTTPException(exc.status, detail=exc.code) from None
