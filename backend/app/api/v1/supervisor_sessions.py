"""Owner lifecycle and status for managed Supervisor sessions."""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import route_principal
from app.api.v1.read_authority import read_identity
from app.database import get_db
from app.models.database import SupervisorSession
from app.services.supervisor_sessions import service
from app.services.supervisor_sessions.terminal_authority import visible_roles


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


class SupervisorSessionRead(SupervisorSessionView):
    # What the caller may do in the Supervisor's terminal: its owner types, watchers only watch.
    my_role: Literal["type", "watch"]


class SupervisorInputWait(BaseModel):
    reason: str
    since: datetime


class SupervisorSessionDetail(SupervisorSessionRead):
    waiting_input: SupervisorInputWait | None = None

    @classmethod
    def from_session(cls, session: SupervisorSession, my_role: str = "watch") -> "SupervisorSessionDetail":
        detail = cls.model_validate({**SupervisorSessionView.model_validate(session).model_dump(), "my_role": my_role})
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


async def _visible_sessions(request: Request, db: AsyncSession, query) -> list[tuple[SupervisorSession, str]]:
    """Own sessions, sessions the caller may watch, and every session for admins, each with the caller's role."""
    try:
        principal = service.require_user(read_identity(request))
    except service.SupervisorSessionError as exc:
        raise HTTPException(exc.status, detail=exc.code) from exc
    sessions = list((await db.scalars(query)).all())
    roles = await visible_roles(db, principal.user_id, principal.role, sessions)
    return [(session, roles[session.id]) for session in sessions if session.id in roles]


@router.get("", response_model=list[SupervisorSessionRead])
async def list_sessions(request: Request, db: AsyncSession = Depends(get_db)):
    visible = await _visible_sessions(request, db, select(SupervisorSession).order_by(SupervisorSession.id.desc()))
    return [
        SupervisorSessionRead.model_validate({**SupervisorSessionView.model_validate(session).model_dump(), "my_role": role})
        for session, role in visible
    ]


@router.get("/{session_id}", response_model=SupervisorSessionDetail)
async def get_session(session_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    visible = await _visible_sessions(request, db, select(SupervisorSession).where(SupervisorSession.id == session_id))
    if not visible:
        raise HTTPException(404, detail="supervisor_session_missing")
    [(session, role)] = visible
    return SupervisorSessionDetail.from_session(session, role)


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
