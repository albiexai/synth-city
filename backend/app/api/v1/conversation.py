"""Links between a user's private chats and their own Supervisor, and the one-time codes for them (v4.7, #2743)."""
import json
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import route_principal
from app.api.v1.read_authority import read_identity
from app.config import settings, slack_set_up
from app.database import get_db
from app.models.database import AgentTeamPreset, ConversationLink, ConversationMessage
from app.models.factory_schemas import Timestamp
from app.services.conversation import channels, links
from app.services.conversation.authority import DeliveryTarget, resolve_link
from app.services.factory_audit_service import derive_actor
from app.services.principal import Principal
from app.services.supervisor_ownership import is_active_admin, teams_acting
from app.services.team_directors_service import UserPolicyError, serialize_for_caller

_NO_STORE = {"Cache-Control": "no-store"}
_BODY_MAX_BYTES = 1024
_MAX_ID = 2**31 - 1
_ACTIVITY_PAGE = 50
_STATUS = {"conversation_link_missing": 404, "conversation_code_limit": 429}  # every other LinkError is a 409


def _no_store(response: Response) -> None:
    response.headers.update(_NO_STORE)


router = APIRouter(dependencies=[Depends(_no_store)])
Database = Annotated[AsyncSession, Depends(get_db)]


class ChannelRead(BaseModel):
    channel: str
    set_up: bool
    connected: bool


class LinkRead(BaseModel):
    id: int
    channel: str
    actor_id: int
    owner_user_id: int
    linked_at: Timestamp
    receives_unprompted: bool
    serves_team: bool
    # Only for a member, who sees no links but their own. Left out for an admin.
    chat_id: str | None = Field(default=None, exclude_if=lambda value: value is None)


class ActivityRead(BaseModel):
    """That a message was sent, and when. Never add its text, its reference, its chat id or its length."""

    owner_user_id: int
    channel: str
    direction: str
    kind: str
    state: str
    created_at: Timestamp


class LinkCodeRead(BaseModel):
    code: str
    expires_at: Timestamp


def _refusal(status: int, detail: str | dict) -> HTTPException:
    return HTTPException(status, detail=detail, headers=_NO_STORE)


def _link_refusal(error: links.LinkError) -> HTTPException:
    code = str(error)
    return _refusal(_STATUS.get(code, 409), code)


def _link_number(link_id: str) -> int:
    """The number in the path. FastAPI's own refusal would repeat the input."""
    if link_id.isascii() and link_id.isdecimal() and len(link_id) <= 10 and int(link_id) <= _MAX_ID:
        return int(link_id)
    raise _refusal(404, "conversation_link_missing")


LinkId = Annotated[int, Depends(_link_number)]


def _signed_in(request: Request) -> Principal:
    """The person behind a user session. The emergency key is nobody's own Supervisor."""
    principal = route_principal(request)
    if principal.credential != "session":
        raise _refusal(403, "signin_required")
    return principal


SignedIn = Annotated[Principal, Depends(_signed_in)]


async def _code_request(request: Request) -> tuple[Literal["slack", "whatsapp"], int | None]:
    """Read a small body. Every refusal is one fixed code and never repeats the input."""
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _BODY_MAX_BYTES:
            raise _refusal(413, "conversation_request_invalid")
        body.extend(chunk)
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        payload = None
    if isinstance(payload, dict) and payload.keys() <= {"channel", "actor_id"}:
        channel, actor_id = payload.get("channel"), payload.get("actor_id")
        if channel in ("slack", "whatsapp") and (actor_id is None or type(actor_id) is int and actor_id > 0):
            return channel, actor_id
    raise _refusal(400, "conversation_request_invalid")


async def _lock(db: AsyncSession, principal: Principal) -> None:
    """Take the policy lock. The caller's session can have ended while this request waited for it."""
    try:
        await serialize_for_caller(db, principal)
    except UserPolicyError as exc:
        raise _refusal(exc.status, exc.detail) from None


async def _read(db: AsyncSession, link: ConversationLink, now: datetime, *, admin: bool) -> LinkRead:
    return LinkRead(
        id=link.id, channel=link.channel, actor_id=link.actor_id, owner_user_id=link.owner_user_id,
        linked_at=link.linked_at, receives_unprompted=link.receives_unprompted,
        serves_team=isinstance(await resolve_link(db, link.id, now=now), DeliveryTarget),
        chat_id=None if admin else link.chat_key)


@router.get("/channels")
async def list_channels() -> list[ChannelRead]:
    """Whether each chat channel is set up and connected at this moment. Nothing else about it."""
    set_up, status = slack_set_up(settings), channels.status("slack")
    return [ChannelRead(channel="slack", set_up=set_up,
                        connected=set_up and status is not None and status.state == "connected")]


@router.get("/links")
async def list_links(request: Request, db: Database) -> list[LinkRead]:
    """The caller's own links. An admin gets everyone's, without any chat id."""
    identity = read_identity(request)
    if identity != "emergency_key" and not isinstance(identity, Principal):
        raise _refusal(401, "signin_required")
    admin = identity == "emergency_key" or identity.role == "admin"
    query = select(ConversationLink).where(ConversationLink.removed_at.is_(None)).order_by(ConversationLink.id)
    if not admin:
        query = query.where(ConversationLink.owner_user_id == identity.user_id)
    now = datetime.utcnow()
    return [await _read(db, link, now, admin=admin) for link in (await db.scalars(query)).all()]


@router.get("/activity")
async def list_activity(db: Database, page: Annotated[int, Query(ge=1, le=_MAX_ID)] = 1) -> list[ActivityRead]:
    """Everyone's messages of the last 30 days, the newest first. For admins."""
    message, link = ConversationMessage, ConversationLink
    rows = await db.execute(
        select(link.owner_user_id, message.channel, message.direction, message.kind, message.state, message.created_at)
        .join(link, link.id == message.link_id).order_by(message.created_at.desc(), message.id.desc())
        .offset((page - 1) * _ACTIVITY_PAGE).limit(_ACTIVITY_PAGE))
    return [ActivityRead(**row._mapping) for row in rows]


@router.post("/link-codes", status_code=201)
async def create_link_code(principal: SignedIn, request: Request, db: Database) -> LinkCodeRead:
    """A one-time code for the caller's own Supervisor. It is shown only in this answer."""
    channel, actor_id = await _code_request(request)
    if not channels.is_set_up(channel):
        raise _refusal(409, "conversation_channel_off")
    await _lock(db, principal)
    if actor_id is None:
        own = await links.users_supervisors(db, principal.user_id)
        if len(own) > 1:
            raise _refusal(409, {"code": "conversation_choose_supervisor",
                                 "supervisors": [await _choice(db, actor) for actor in own]})
        if not own:
            raise _refusal(409, "conversation_no_supervisor")
        actor_id = own[0]
    try:
        code, expires_at = await links.create_code(
            db, user_id=principal.user_id, channel=channel, actor_id=actor_id, now=datetime.utcnow())
    except links.LinkError as exc:
        raise _link_refusal(exc) from None
    return LinkCodeRead(code=code, expires_at=expires_at)


async def _choice(db: AsyncSession, actor_id: int) -> dict:
    teams = await db.execute(select(AgentTeamPreset.id, AgentTeamPreset.name).where(
        AgentTeamPreset.id.in_(await teams_acting(db, actor_id) or ())).order_by(AgentTeamPreset.id))
    return {"actor_id": actor_id, "teams": [{"id": team.id, "name": team.name} for team in teams]}


@router.put("/links/{link_id}/unprompted")
async def choose_unprompted_chat(principal: SignedIn, link_id: LinkId, db: Database) -> LinkRead:
    """Send the messages that the Supervisor starts itself to this chat of its owner."""
    await _lock(db, principal)
    try:
        link = await links.choose_unprompted(db, link_id, user_id=principal.user_id)
    except links.LinkError as exc:
        raise _link_refusal(exc) from None
    return await _read(db, link, datetime.utcnow(), admin=principal.role == "admin")


@router.delete("/links/{link_id}", status_code=204)
async def remove_link(link_id: LinkId, request: Request, db: Database) -> None:
    """End a link of the caller. An admin, or the emergency key, can end every link."""
    principal = route_principal(request)
    await _lock(db, principal)
    owner = await db.scalar(select(ConversationLink.owner_user_id).where(
        ConversationLink.id == link_id, ConversationLink.removed_at.is_(None)))
    own = principal.credential == "session" and owner == principal.user_id
    if owner is None or not (
            own or principal.credential == "emergency_key" or await is_active_admin(db, principal.user_id)):
        raise _refusal(404, "conversation_link_missing")
    await links.remove_link(
        db, link_id, reason="owner" if own else "admin", now=datetime.utcnow(),
        recording_actor=derive_actor(actor_kind="operator", via=principal.via))
