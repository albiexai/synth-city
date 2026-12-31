"""The message routes of the factory's maintainer and of a team's Supervisor (#3229)."""

from collections.abc import Awaitable
from typing import Annotated, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.external_agent_mail import external_actor
from app.api.v1.read_authority import read_identity
from app.database import get_db
from app.models.database import MailExternalActor
from app.models.factory_schemas import Timestamp
from app.services import maintainer_messages as messages
from app.services.conversation.limits import IDEMPOTENCY_KEY_PATTERN
from app.services.factory_maintainer import authenticate_maintainer
from app.services.maintainer_caller import MAINTAINER_TOKEN_HEADER
from app.services.principal import Principal
from app.services.supervisor_caller import OTHER_CREDENTIALS
from app.services.team_directors_service import UserPolicyError


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(dependencies=[Depends(_no_store)])
Database = Annotated[AsyncSession, Depends(get_db)]
RowId = Annotated[int, Path(ge=1, le=2**31 - 1)]
MAINTAINER, SUPERVISOR = "/maintainer/messages", "/external/agent-mail/maintainer-messages"
T = TypeVar("T")


async def maintainer_caller(request: Request, db: Database) -> messages.MaintainerCaller:
    """The table has the maintainer's routes as inline, so each one must have this check."""
    tokens = request.headers.getlist(MAINTAINER_TOKEN_HEADER)
    if not tokens:
        raise HTTPException(401, detail="signin_required")
    if len(tokens) != 1 or any(header in request.headers for header in OTHER_CREDENTIALS):
        raise HTTPException(400, detail="maintainer_mixed_credentials")
    try:
        row = await authenticate_maintainer(db, tokens[0])
    except UserPolicyError as refused:
        await db.rollback()  # The check is an update, so a wrong token would keep SQLite's write lock.
        raise HTTPException(refused.status, detail=refused.detail) from None
    return messages.MaintainerCaller(row.id, row.token_sha256)


Maintainer = Annotated[messages.MaintainerCaller, Depends(maintainer_caller)]
Supervisor = Annotated[MailExternalActor, Depends(external_actor)]


class MessageSend(BaseModel):
    team_id: Annotated[int, Field(ge=1, le=2**31 - 1)]
    text: str
    idempotency_key: Annotated[str, StringConstraints(pattern=f"^{IDEMPOTENCY_KEY_PATTERN}$")]


class MessageSent(BaseModel):
    id: int


class SupervisorSend(MessageSend):
    urgent: bool = False


class SupervisorSent(MessageSent):
    maintainer_last_seen_at: Timestamp | None


TeamFilter = Annotated[int | None, Query(ge=1, le=2**31 - 1)]


class MessageRead(MessageSent):
    team_id: int
    team_name: str
    text: str
    created_at: Timestamp


class UnreadMessages(BaseModel):
    """The oldest 50. Mark them as read to get the next ones."""

    messages: list[MessageRead]


class HistoryMessage(MessageRead):
    maintainer_name: str
    direction: messages.Direction
    read_at: Timestamp | None
    urgent: bool


class HistoryPage(BaseModel):
    messages: list[HistoryMessage]
    next_before: int | None


async def _answer(db: AsyncSession, work: Awaitable[T]) -> T:
    try:
        result = await work
    except messages.MessageRefused as refused:
        if refused.code == "maintainer_message_limit":
            await db.commit()  # Keep the bounded refusal marker even though no message was stored.
        else:
            await db.rollback()
        headers = {"Retry-After": str(refused.retry_after)} if refused.retry_after else None
        raise HTTPException(refused.status, detail=refused.code, headers=headers) from None
    await db.commit()
    return result


@router.get("/agent-mail/maintainer-messages", response_model=HistoryPage)
async def read_history_as_human(
    request: Request, db: Database, before: Annotated[int | None, Query(ge=1, le=2**31 - 1)] = None,
):
    identity = read_identity(request)
    if not isinstance(identity, Principal) or identity.credential != "session":
        raise HTTPException(403, detail="signin_required")
    director_id = None if identity.role == "admin" else identity.user_id
    return await _answer(db, messages.read_history(db, director_id, before))


@router.get(MAINTAINER, response_model=UnreadMessages)
async def read_messages_as_maintainer(
    caller: Maintainer, db: Database, wait_seconds: Annotated[int, Query(ge=0, le=messages.WAIT_MAX_SECONDS)] = 0,
):
    return {"messages": await _answer(db, messages.read_as_maintainer(db, caller, wait_seconds))}


@router.post(MAINTAINER, response_model=MessageSent, status_code=201)
async def send_message_as_maintainer(payload: MessageSend, caller: Maintainer, db: Database):
    return {"id": await _answer(db, messages.send_as_maintainer(
        db, caller, payload.team_id, payload.text, payload.idempotency_key))}


@router.post(MAINTAINER + "/{message_id}/read", status_code=204)
async def mark_message_as_maintainer(message_id: RowId, caller: Maintainer, db: Database):
    await _answer(db, messages.mark_as_maintainer(db, caller, message_id))


@router.get(SUPERVISOR, response_model=UnreadMessages)
async def read_messages_as_supervisor(actor: Supervisor, db: Database, team_id: TeamFilter = None):
    return {"messages": await _answer(db, messages.read_as_supervisor(db, actor, team_id))}


@router.post(SUPERVISOR, response_model=SupervisorSent, status_code=201)
async def send_message_as_supervisor(payload: SupervisorSend, actor: Supervisor, db: Database):
    message_id, last_seen = await _answer(db, messages.send_as_supervisor(
        db, actor, payload.team_id, payload.text, payload.idempotency_key, payload.urgent))
    return {"id": message_id, "maintainer_last_seen_at": last_seen}


@router.post(SUPERVISOR + "/{message_id}/read", status_code=204)
async def mark_message_as_supervisor(message_id: RowId, actor: Supervisor, db: Database, team_id: TeamFilter = None):
    await _answer(db, messages.mark_as_supervisor(db, actor, message_id, team_id))
