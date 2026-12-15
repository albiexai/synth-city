"""Owner lifecycle and status for managed Supervisor sessions."""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import route_principal
from app.api.v1.read_authority import read_identity
from app.database import get_db
from app.models.database import SupervisorSession
from app.services.supervisor_sessions import service


def require_signin() -> None:
    try:
        service.require_signin()
    except service.SupervisorSessionError as exc:
        raise HTTPException(exc.status, detail=exc.code) from exc


router = APIRouter()


class SupervisorSessionView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    actor_id: int
    owner_user_id: int
    preset_id: int
    scope_id: int
    provider: str
    model: str | None
    effort: str | None
    state: str
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    end_reason: str | None


class SupervisorInputWait(BaseModel):
    reason: str
    since: datetime


class SupervisorSessionDetail(SupervisorSessionView):
    waiting_input: SupervisorInputWait | None = None

    @classmethod
    def from_session(cls, session: SupervisorSession) -> "SupervisorSessionDetail":
        detail = cls.model_validate(session)
        if session.state == "running" and session.waiting_input_reason and session.waiting_input_since:
            detail.waiting_input = SupervisorInputWait(reason=session.waiting_input_reason, since=session.waiting_input_since)
        return detail


@router.post("", response_model=SupervisorSessionView, status_code=201)
async def launch(payload: service.SupervisorLaunch, request: Request, db: AsyncSession = Depends(get_db)):
    principal = route_principal(request)
    # Release the session touch before taking the policy write lock.
    await db.commit()
    try:
        return await service.launch(db, principal, payload)
    except service.SupervisorSessionError as exc:
        raise HTTPException(exc.status, detail=exc.code) from exc


def _visible_sessions(request: Request):
    try:
        principal = service.require_user(read_identity(request))
    except service.SupervisorSessionError as exc:
        raise HTTPException(exc.status, detail=exc.code) from exc
    query = select(SupervisorSession)
    if principal.role != "admin":
        query = query.where(SupervisorSession.owner_user_id == principal.user_id)
    return query


@router.get("", response_model=list[SupervisorSessionView])
async def list_sessions(request: Request, db: AsyncSession = Depends(get_db)):
    query = _visible_sessions(request).order_by(SupervisorSession.id.desc())
    return (await db.scalars(query)).all()


@router.get("/{session_id}", response_model=SupervisorSessionDetail)
async def get_session(session_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    session = await db.scalar(_visible_sessions(request).where(SupervisorSession.id == session_id))
    if session is None:
        raise HTTPException(404, detail="supervisor_session_missing")
    return SupervisorSessionDetail.from_session(session)


@router.post("/{session_id}/stop", response_model=SupervisorSessionView)
async def stop(session_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    principal = route_principal(request)
    await db.commit()
    try:
        return await service.stop(db, principal, session_id)
    except service.SupervisorSessionError as exc:
        raise HTTPException(exc.status, detail=exc.code) from exc


@router.post("/{session_id}/restart", response_model=SupervisorSessionView)
async def restart(
    session_id: int, payload: service.SupervisorRestart, request: Request, db: AsyncSession = Depends(get_db),
):
    principal = route_principal(request)
    await db.commit()
    try:
        return await service.restart(db, principal, session_id, payload)
    except service.SupervisorSessionError as exc:
        raise HTTPException(exc.status, detail=exc.code) from exc
