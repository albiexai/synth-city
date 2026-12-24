"""The one-time code that signs in the first admin on the factory's own computer.

Issue, redemption and "sign out everywhere" take the policy lock before they read or change a code.
"""

import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import token_urlsafe

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import FactoryUser, SigninAttempt
from app.services.factory_audit_service import derive_actor, record_event
from app.services.github_signin import SigninError
from app.services.team_directors_service import serialize_policy_write
from app.services.user_bootstrap import bootstrap_user_id
from app.services.user_sessions import SessionClient, create_session

_FLOW = "local"
_SOURCE = "local_signin"
_CODE = re.compile(r"[A-Za-z0-9_-]{32}")
_CODE_LIFETIME = timedelta(minutes=10)


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _digest(code: str) -> str:
    return sha256(f"local-code:{code}".encode()).hexdigest()


async def delete_local_codes(db: AsyncSession) -> None:
    """Make every code stop working. The caller holds the policy lock."""
    await db.execute(delete(SigninAttempt).where(SigninAttempt.flow == _FLOW))


async def issue_local_code(db: AsyncSession) -> str:
    """Return a new code once. Only its digest is stored, and every older code stops working."""
    code = token_urlsafe(24)
    async with db.begin():
        await serialize_policy_write(db)
        now = _utc_now()
        await delete_local_codes(db)
        db.add(SigninAttempt(
            handle_sha256=_digest(code), flow=_FLOW, created_at=now, expires_at=now + _CODE_LIFETIME,
        ))
        await record_event(
            db, event_kind="local_signin_code_issued", source=_SOURCE, occurred_at=now,
            actor=derive_actor(actor_kind="system"), action_outcome="applied",
        )
    return code


async def redeem_local_code(
    db: AsyncSession, code: str, client: SessionClient, remember: bool, user_agent: str | None,
) -> tuple[str, FactoryUser]:
    """Exchange a live code for one session of the first admin. A failure leaves the code usable."""
    if _CODE.fullmatch(code) is None:
        raise SigninError(400, "local_code_invalid")
    this_code = (SigninAttempt.handle_sha256 == _digest(code), SigninAttempt.flow == _FLOW)
    # A wrong code is refused here, so it never waits for the factory write lock or holds it.
    async with db.begin():
        live = await db.scalar(select(SigninAttempt.id).where(
            *this_code, SigninAttempt.consumed_at.is_(None), SigninAttempt.expires_at > _utc_now(),
        ))
    if live is None:
        raise SigninError(400, "local_code_invalid")
    async with db.begin():
        await serialize_policy_write(db)
        # Read the clock under the lock: the code can expire during the wait.
        now = _utc_now()
        used = await db.scalar(update(SigninAttempt).where(
            *this_code, SigninAttempt.consumed_at.is_(None), SigninAttempt.expires_at > now,
        ).values(consumed_at=now).returning(SigninAttempt.id))
        if used is None:
            raise SigninError(400, "local_code_invalid")
        user = await db.get_one(FactoryUser, await bootstrap_user_id(db))
        user.last_signed_in_at = now
        token = await create_session(db, user.id, client, user_agent, method="local", remember=remember)
        await record_event(
            db, event_kind="user_signin", source=_SOURCE, occurred_at=now,
            actor={"actor_kind": "user", "actor_user_id": user.id, "via": "api"},
            action_outcome="applied", sanitized_reason=f"client={client}",
        )
    return token, user
