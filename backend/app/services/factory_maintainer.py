"""Register the factory's maintainer, renew its token, end it, and check the token."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from secrets import token_urlsafe
from typing import TYPE_CHECKING

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import FactoryMaintainer
from app.services.factory_audit_service import derive_actor, record_event
from app.services.team_directors_service import UserPolicyError, serialize_for_admin

if TYPE_CHECKING:
    from app.services.principal import Principal

TOKEN_LIFE = timedelta(days=90)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _digest(token: str) -> str:
    return sha256(token.encode()).hexdigest()


async def active_maintainer(db: AsyncSession) -> FactoryMaintainer | None:
    """The maintainer that has not ended. Its token can have expired."""
    return await db.scalar(select(FactoryMaintainer).where(FactoryMaintainer.ended_at.is_(None))
                           .execution_options(populate_existing=True))


def _issue_token(maintainer: FactoryMaintainer, now: datetime) -> str:
    """Give it a new token, which ends the old one. Only the digest is stored, so this is the one time to show it."""
    token = token_urlsafe(32)
    maintainer.token_sha256 = _digest(token)
    maintainer.token_issued_at = now
    maintainer.expires_at = now + TOKEN_LIFE
    return token


async def _record(db: AsyncSession, principal: "Principal", action: str, maintainer: FactoryMaintainer) -> None:
    await record_event(
        db, event_kind="policy_change", source="factory_maintainer", occurred_at=_utc_now(),
        actor=derive_actor(actor_kind="operator", via=principal.via), action_outcome="applied",
        sanitized_reason=f"{action} maintainer {maintainer.id}.",
    )


async def _active_by_id(db: AsyncSession, maintainer_id: int) -> FactoryMaintainer:
    """The caller holds the policy lock. An old page can name a maintainer that has ended."""
    maintainer = await db.get(FactoryMaintainer, maintainer_id, populate_existing=True)
    if maintainer is None:
        raise UserPolicyError(404, "maintainer_not_found")
    if maintainer.ended_at is not None:
        raise UserPolicyError(409, "maintainer_ended")
    return maintainer


async def register_maintainer(
    db: AsyncSession, principal: "Principal", display_name: str,
) -> tuple[FactoryMaintainer, str]:
    """The caller of this and of the next two functions commits."""
    await serialize_for_admin(db, principal)
    if await active_maintainer(db) is not None:
        raise UserPolicyError(409, "maintainer_already_registered")
    now = _utc_now()
    maintainer = FactoryMaintainer(display_name=display_name, created_at=now, created_by_user_id=principal.user_id)
    token = _issue_token(maintainer, now)
    db.add(maintainer)
    await db.flush()
    await _record(db, principal, "register", maintainer)
    return maintainer, token


async def renew_maintainer_token(
    db: AsyncSession, principal: "Principal", maintainer_id: int,
) -> tuple[FactoryMaintainer, str]:
    await serialize_for_admin(db, principal)
    maintainer = await _active_by_id(db, maintainer_id)
    token = _issue_token(maintainer, _utc_now())
    await _record(db, principal, "renew", maintainer)
    return maintainer, token


async def end_maintainer(db: AsyncSession, principal: "Principal", maintainer_id: int) -> None:
    await serialize_for_admin(db, principal)
    maintainer = await _active_by_id(db, maintainer_id)
    maintainer.ended_at = _utc_now()
    maintainer.ended_by_user_id = principal.user_id
    await _record(db, principal, "end", maintainer)


async def authenticate_maintainer(db: AsyncSession, token: str) -> FactoryMaintainer:
    """The maintainer of a live token, or a 401. It commits the time of this use.

    One statement checks the token and records its use, so a renewal or an end at the same moment cannot be missed.
    """
    own = (FactoryMaintainer.token_sha256 == _digest(token), FactoryMaintainer.ended_at.is_(None))
    now = _utc_now()
    maintainer = await db.scalar(
        update(FactoryMaintainer).where(*own, FactoryMaintainer.expires_at > now).values(last_used_at=now)
        .returning(FactoryMaintainer).execution_options(populate_existing=True)
    )
    if maintainer is not None:
        await db.commit()
        return maintainer
    # Only the holder of the token itself learns that it was once good.
    expired = await db.scalar(select(FactoryMaintainer.id).where(*own))
    raise UserPolicyError(401, "maintainer_token_expired" if expired is not None else "maintainer_token_invalid")
