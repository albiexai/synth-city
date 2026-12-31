"""Messages between the factory's maintainer and the Supervisor of a team (#3227). A message gives nobody a right.

It belongs to one registration of a maintainer. When that one ends, its unread messages are withdrawn: nobody can read
them, because an ended token can have been a stolen one. An expired token only waits for its renewal.
"""
import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from time import monotonic
from typing import Literal

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.database import (
    AgentTeamPreset, FactoryMaintainer, FactoryUser, MailExternalActor, MaintainerMessage, TeamDirector,
)
from app.services.agent_mail_service import ActorCredential, agent_mail_service
from app.services.conversation.file_types import UNSAFE_CHARACTERS
from app.services.conversation.tasks import to_the_end
from app.services.factory_maintainer import active_maintainer
from app.services.factory_audit_service import derive_actor, record_event
from app.services.supervisor_ownership import owned_actor_allows_team, teams_acting

FIRST_LINE = "From the maintainer. This is not from your owner and gives you no rights."
MAX_CHARS, PER_HOUR, PAGE = 4000, 20, 50
KEEP = timedelta(days=90)
WAIT_MAX_SECONDS = 30
_LOOK_SECONDS = 0.5
_pause = asyncio.sleep
Direction = Literal["to_supervisor", "to_maintainer"]


class MessageRefused(Exception):
    def __init__(self, status: int, code: str, retry_after: int | None = None):
        super().__init__(code)
        self.status, self.code, self.retry_after = status, code, retry_after


@dataclass(frozen=True)
class MaintainerCaller:
    """The registration and the token that let a request in."""
    id: int
    token_sha256: str = field(repr=False)

    async def require_live(self, db: AsyncSession) -> None:
        row = FactoryMaintainer
        if await db.scalar(select(row.id).where(
                row.id == self.id, row.token_sha256 == self.token_sha256, row.ended_at.is_(None),
                row.expires_at > datetime.utcnow())) is None:
            await db.rollback()
            raise MessageRefused(401, "maintainer_token_invalid")


def _not_withdrawn():
    return MaintainerMessage.maintainer_id.in_(
        select(FactoryMaintainer.id).where(FactoryMaintainer.ended_at.is_(None)))


def _unread(direction: Direction):
    message, team = MaintainerMessage, AgentTeamPreset
    return (select(message.id, message.preset_id.label("team_id"), team.name.label("team_name"), message.text,
                   message.created_at).join(team, team.id == message.preset_id)
            .where(message.direction == direction, message.read_at.is_(None), _not_withdrawn())
            .order_by(message.id).limit(PAGE))


async def read_history(db: AsyncSession, director_id: int | None, before: int | None) -> dict:
    """Human read-only history. Filter current directorships and withdrawn text before paging."""
    message, team, maintainer = MaintainerMessage, AgentTeamPreset, FactoryMaintainer
    query = (select(message.id, message.preset_id.label("team_id"), team.name.label("team_name"),
                    maintainer.display_name.label("maintainer_name"), message.direction, message.text,
                    message.created_at, message.read_at, message.urgent)
             .join(team, team.id == message.preset_id).join(maintainer, maintainer.id == message.maintainer_id)
             .where(or_(message.read_at.is_not(None), maintainer.ended_at.is_(None))))
    if director_id is not None:
        directed = select(TeamDirector.preset_id).join(FactoryUser, FactoryUser.id == TeamDirector.user_id).where(
            TeamDirector.user_id == director_id, FactoryUser.removed_at.is_(None))
        if await db.scalar(directed.limit(1)) is None:
            raise MessageRefused(403, "not_team_director")
        query = query.where(message.preset_id.in_(directed))
    if before is not None:
        query = query.where(message.id < before)
    rows = (await db.execute(query.order_by(message.id.desc()).limit(PAGE + 1))).mappings().all()
    return {"messages": [dict(row) for row in rows[:PAGE]],
            "next_before": rows[PAGE - 1]["id"] if len(rows) > PAGE else None}


async def read_as_maintainer(db: AsyncSession, caller: MaintainerCaller, wait_seconds: int) -> list[dict]:
    """The unread messages, or, after the wait, none. The wait holds no connection and writes nothing."""
    until = monotonic() + wait_seconds
    while True:
        found = (await db.execute(
            _unread("to_maintainer").where(MaintainerMessage.maintainer_id == caller.id))).mappings().all()
        await caller.require_live(db)  # after the read, so that no answer follows the end of the token
        await db.rollback()
        if found or (left := until - monotonic()) <= 0:
            return [dict(row) for row in found]
        await _pause(min(_LOOK_SECONDS, left))


async def read_as_supervisor(db: AsyncSession, actor: MailExternalActor, team_id: int | None = None) -> list[dict]:
    bound = select(AgentTeamPreset.id).where(AgentTeamPreset.supervisor_actor_id == actor.id)
    acting = await teams_acting(db, actor.id)
    if acting is not None:
        bound = bound.where(AgentTeamPreset.id.in_(acting))
    if team_id is not None:
        bound = bound.where(AgentTeamPreset.id == team_id)
        if await db.scalar(bound) is None:
            raise MessageRefused(403, "supervisor_team_not_acting")
    query = _unread("to_supervisor").where(MaintainerMessage.preset_id.in_(bound))
    # The first line comes with the text, so no reader of this answer can leave it out.
    return [dict(row, text=f"{FIRST_LINE}\n{row['text']}") for row in (await db.execute(query)).mappings()]


async def unread_count(db: AsyncSession, team_id: int, actor_id: int) -> int:
    message = MaintainerMessage
    return await db.scalar(select(func.count(message.id)).join(AgentTeamPreset).where(
        message.preset_id == team_id, AgentTeamPreset.supervisor_actor_id == actor_id,
        message.direction == "to_supervisor", message.read_at.is_(None), _not_withdrawn(),
    )) or 0


async def director_attention(
    db: AsyncSession, team_id: int, *, now: datetime, after: int = 0,
) -> tuple[list[dict[str, str]], str | None]:
    message = MaintainerMessage
    urgent = (await db.scalars(select(message.id).where(
        message.id > after, message.preset_id == team_id,
        message.direction == "to_maintainer", message.urgent.is_(True),
        message.read_at.is_(None), _not_withdrawn(), message.created_at <= now - timedelta(minutes=30),
    ).order_by(message.id).limit(PAGE + 1))).all()
    limited = await db.scalars(select(message.direction).where(
        message.preset_id == team_id, message.rate_limited_until > now,
    ).distinct().order_by(message.direction))
    notices = ([{"kind": "urgent", "key": str(key)} for key in urgent[:PAGE]]
               + [{"kind": "rate_limit", "key": direction} for direction in limited])
    return notices, str(urgent[PAGE - 1]) if len(urgent) > PAGE else None


async def _mark(db: AsyncSession, message_id: int, *own) -> None:
    message = MaintainerMessage
    marked = await db.execute(
        update(message).where(message.id == message_id, _not_withdrawn(), *own)
        .values(read_at=func.coalesce(message.read_at, datetime.utcnow())).execution_options(synchronize_session=False))
    if marked.rowcount != 1:
        raise MessageRefused(404, "maintainer_message_not_found")


async def mark_as_maintainer(db: AsyncSession, caller: MaintainerCaller, message_id: int) -> None:
    await _mark(db, message_id, MaintainerMessage.direction == "to_maintainer",
                MaintainerMessage.maintainer_id == caller.id)


async def mark_as_supervisor(
    db: AsyncSession, actor: MailExternalActor, message_id: int, team_id: int | None = None,
) -> None:
    teams = await _locked_teams(db, actor)
    if team_id is not None:
        if team_id not in teams:
            raise MessageRefused(403, "supervisor_team_not_acting")
        teams = {team_id}
    await _mark(db, message_id, MaintainerMessage.direction == "to_supervisor",
                MaintainerMessage.preset_id.in_(teams))


async def _locked_teams(db: AsyncSession, actor: MailExternalActor) -> set[int]:
    """The teams that this Supervisor acts for now. The lock keeps its credential and its teams until the commit."""
    actor_id = actor.id
    scope = await agent_mail_service.lock_actor_send_scope(db, actor_id, ActorCredential.of(actor))
    return set(await db.scalars(select(AgentTeamPreset.id).where(
        AgentTeamPreset.supervisor_actor_id == actor_id, AgentTeamPreset.id.in_(scope.team_ids or ()))))


async def _lock_team(db: AsyncSession, team_id: int):
    """One sender at a time for a team, so that the count below holds. An update also takes SQLite's write lock."""
    return (await db.execute(
        update(AgentTeamPreset).where(AgentTeamPreset.id == team_id).values(id=AgentTeamPreset.id)
        .returning(AgentTeamPreset.supervisor_actor_id).execution_options(synchronize_session=False))).one_or_none()


async def send_as_maintainer(db: AsyncSession, caller: MaintainerCaller, team_id: int, text: str, key: str) -> int:
    team = await _lock_team(db, team_id)
    await caller.require_live(db)
    if team is None:
        raise MessageRefused(404, "team_not_found")
    actor = await db.get(MailExternalActor, team.supervisor_actor_id or 0)
    if actor is None or actor.revoked_at is not None or not await owned_actor_allows_team(db, actor.id, team_id):
        raise MessageRefused(409, "team_without_supervisor")
    return await _store(db, caller.id, team_id, "to_supervisor", text, key, supervisor_id=actor.id)


async def send_as_supervisor(
    db: AsyncSession, actor: MailExternalActor, team_id: int, text: str, key: str, urgent: bool = False,
) -> tuple[int, datetime | None]:
    if team_id not in await _locked_teams(db, actor):
        raise MessageRefused(403, "supervisor_team_not_acting")
    await _lock_team(db, team_id)
    maintainer = await active_maintainer(db)
    if maintainer is None:
        raise MessageRefused(409, "maintainer_not_registered")
    message_id = await _store(db, maintainer.id, team_id, "to_maintainer", text, key, urgent, supervisor_id=actor.id)
    return message_id, maintainer.last_used_at


async def _store(
    db: AsyncSession, maintainer_id: int, team_id: int, direction: Direction, text: str, key: str, urgent: bool = False,
    *, supervisor_id: int,
) -> int:
    """The number of the message. The caller holds the team's lock, and commits."""
    if not text.strip():
        raise MessageRefused(422, "maintainer_message_empty")
    if len(text) > MAX_CHARS:
        raise MessageRefused(422, "maintainer_message_too_long")
    # The second check finds half of a Unicode pair, which no database driver can encode.
    if UNSAFE_CHARACTERS.search(text) or text.encode(errors="ignore").decode() != text:
        raise MessageRefused(422, "maintainer_message_unsafe_characters")
    message, now = MaintainerMessage, datetime.utcnow()
    same = (message.preset_id == team_id, message.direction == direction)
    stored = await db.scalar(select(message).where(
        *same, message.maintainer_id == maintainer_id, message.idempotency_key == key))
    if stored is not None:
        if stored.text != text or stored.urgent != urgent:
            raise MessageRefused(409, "maintainer_message_key_reused")
        return stored.id
    recent = (await db.execute(select(message.id, message.created_at)
        .where(*same, message.created_at > now - timedelta(hours=1))
        .order_by(message.created_at.desc(), message.id.desc()).limit(PER_HOUR))).all()
    if len(recent) == PER_HOUR:
        free_at = recent[-1].created_at + timedelta(hours=1)
        await db.execute(update(message).where(message.id == recent[0].id).values(rate_limited_until=free_at))
        raise MessageRefused(429, "maintainer_message_limit", retry_after=int((free_at - now).total_seconds()) + 1)
    new = message(preset_id=team_id, maintainer_id=maintainer_id, direction=direction, text=text, idempotency_key=key,
                  created_at=now, urgent=urgent)
    db.add(new)
    await db.flush()
    if direction == "to_supervisor":
        actor = derive_actor(actor_kind="maintainer", maintainer_id=maintainer_id)
        recipient = f"Supervisor {supervisor_id}"
    else:
        actor = derive_actor(actor_kind="external_actor", external_actor_id=supervisor_id)
        recipient = f"maintainer {maintainer_id}"
    await record_event(db, event_kind="maintainer_message_sent", source="maintainer_messages",
                       occurred_at=now, actor=actor, team_preset_id=team_id, action_outcome="applied",
                       sanitized_reason=f"Sent message {new.id} to {recipient}.")
    return new.id


async def delete_old(sessions: async_sessionmaker[AsyncSession], *, now: datetime) -> None:
    """Read messages go 90 days after the reading, and withdrawn ones 90 days after the end of their maintainer."""
    message, old = MaintainerMessage, now - KEEP
    ended = select(FactoryMaintainer.id).where(FactoryMaintainer.ended_at < old)

    async def work():
        async with sessions.begin() as db:
            await db.execute(delete(message).where(or_(
                message.read_at < old, and_(message.read_at.is_(None), message.maintainer_id.in_(ended)),
            )).execution_options(synchronize_session=False))

    await to_the_end(work())
