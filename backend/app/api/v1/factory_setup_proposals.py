"""Pane-only submission and owner-only decisions for setup proposals."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.conversation_agent import ReplyingSupervisor, _no_store
from app.api.v1.deps import route_authority_identity
from app.api.v1.read_authority import read_identity
from app.database import get_db
from app.services.factory_setup import proposals, runner
from app.services.factory_setup.contracts import (
    PlanHash,
    SetupId,
    SetupModel,
    SetupRequest,
)

router = APIRouter(prefix="/factory/setup-proposals", tags=["Factory"], dependencies=[Depends(_no_store)])
Database = Annotated[AsyncSession, Depends(get_db)]
_NO_STORE = {"Cache-Control": "no-store"}
# The bounded request includes a path of up to 4096 characters, also in escaped JSON.
_MAX_FORM_BYTES = 64 * 1024


class Approval(SetupModel):
    plan_hash: PlanHash


def _refusal(exc: runner.SetupRunError) -> HTTPException:
    return HTTPException(exc.status, detail=exc.code, headers=_NO_STORE)


@router.post("")
async def submit(request: Request, db: Database, caller: ReplyingSupervisor):
    try:
        proposals.require_supported()
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > _MAX_FORM_BYTES:
                raise HTTPException(413, detail="setup_request_invalid", headers=_NO_STORE)
            body.extend(chunk)
        try:
            payload = SetupRequest.model_validate_json(body)
        except ValidationError:
            raise HTTPException(422, detail="setup_request_invalid", headers=_NO_STORE) from None
        return await proposals.proposal_store.submit(db, caller, payload)
    except runner.SetupRunError as exc:
        raise _refusal(exc) from None


@router.get("")
async def list_open(request: Request, db: Database):
    try:
        return await proposals.proposal_store.list_open(db, read_identity(request))
    except runner.SetupRunError as exc:
        raise _refusal(exc) from None


@router.get("/{proposal_id}")
async def state(request: Request, db: Database, proposal_id: SetupId):
    try:
        return await proposals.proposal_store.state(db, read_identity(request), proposal_id)
    except runner.SetupRunError as exc:
        raise _refusal(exc) from None


@router.post("/{proposal_id}/preview")
async def preview(request: Request, db: Database, proposal_id: SetupId):
    try:
        return await proposals.proposal_store.preview(db, route_authority_identity(request), proposal_id)
    except runner.SetupRunError as exc:
        raise _refusal(exc) from None


@router.post("/{proposal_id}/approve", status_code=202)
async def approve(request: Request, db: Database, proposal_id: SetupId, payload: Approval):
    try:
        return await proposals.proposal_store.approve(db, route_authority_identity(request), proposal_id, payload.plan_hash)
    except runner.SetupRunError as exc:
        raise _refusal(exc) from None


@router.post("/{proposal_id}/decline")
async def decline(request: Request, db: Database, proposal_id: SetupId):
    try:
        return await proposals.proposal_store.decline(db, route_authority_identity(request), proposal_id)
    except runner.SetupRunError as exc:
        raise _refusal(exc) from None
