"""Create, resolve and revoke opaque user sessions."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from secrets import token_urlsafe
from typing import Literal

from sqlalchemy import func, insert, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, settings
from app.models.database import FactoryUser, UserSession
from app.services.github_offline import is_test_github_base
from app.services.public_url import public_https_url

USER_SESSION_HEADER = "x-synth-city-user-session"
DeviceClient = Literal["device", "mobile"]
SessionClient = Literal["browser", "device", "mobile"]
_TOUCH_INTERVAL = timedelta(minutes=5)


def missing_signin_settings(config: Settings | None = None) -> tuple[str, ...]:
    if config is None:
        config = settings
    return tuple(
        name for name in (
            "github_oauth_client_id",
            "github_oauth_client_secret",
            "operator_token",
            "synth_city_public_url",
            "mail_capability_tokens_required",
        )
        if not getattr(config, name)
    )


def required_signin() -> bool:
    """Do the v4.7 rules apply?"""
    return settings.signin_required


def signin_enabled() -> bool:
    """Must a person sign in?"""
    return required_signin() or not missing_signin_settings()


def unusable_github_settings(config: Settings | None = None) -> tuple[str, ...]:
    """The settings that keep GitHub sign-in off. With the switch off, these are v4.6's five."""
    if config is None:
        config = settings
    if not config.signin_required:
        return missing_signin_settings(config)
    address = config.synth_city_public_url
    usable = {
        "github_oauth_client_id": bool(config.github_oauth_client_id.strip()),
        "github_oauth_client_secret": bool(config.github_oauth_client_secret.strip()),
        # A test instance has a loopback address. The same rule admits its fake GitHub.
        "synth_city_public_url": public_https_url(address) is not None or is_test_github_base(address, config),
    }
    return tuple(name for name, ok in usable.items() if not ok)


def github_signin_available() -> bool:
    """Can a person sign in with GitHub?"""
    return not unusable_github_settings()


def device_flow_enabled() -> bool:
    return github_signin_available() and bool(getattr(settings, "github_device_flow_enabled", False))


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def session_is_idle(client: str, last_used_at: datetime, now: datetime) -> bool:
    idle_minutes = settings.mobile_session_idle_minutes if client == "mobile" else settings.user_session_idle_minutes
    return last_used_at < now - timedelta(minutes=idle_minutes)


async def create_session(
    db: AsyncSession, user_id: int, client: SessionClient, user_agent: str | None,
) -> str:
    """Create the row and return the newly generated token once."""
    token = token_urlsafe(32)
    now = _utc_now()
    hours = settings.mobile_session_max_hours if client == "mobile" else settings.user_session_max_hours
    if client == "device":
        hours = min(hours, 24)
    # Serialize issue and removal on the same user. PostgreSQL takes a row
    # lock, and SQLite serializes writers for the INSERT SELECT statement.
    values = select(
        FactoryUser.id, literal(sha256(token.encode()).hexdigest()), literal(client),
        literal(now), literal(now), literal(now + timedelta(hours=hours)),
        literal(user_agent[:200] if user_agent is not None else None),
    ).where(FactoryUser.id == user_id, FactoryUser.removed_at.is_(None)).with_for_update()
    created = await db.scalar(insert(UserSession).from_select(
        ["user_id", "token_sha256", "client", "created_at", "last_used_at", "expires_at", "user_agent"], values,
    ).returning(UserSession.id))
    if created is None:
        raise ValueError("Cannot create a session for an inactive user")
    return token


async def resolve_session_identity(
    db: AsyncSession, token: str, now: datetime, *, mobile_only: bool = False, touch: bool = True,
) -> tuple[FactoryUser, int] | None:
    """Resolve an active user and the session row that authenticated them."""
    if not token:
        return None
    if now.tzinfo is not None:
        now = now.astimezone(timezone.utc).replace(tzinfo=None)
    statement = (
        select(FactoryUser, UserSession.id, UserSession.last_used_at, UserSession.client)
        .join(UserSession, UserSession.user_id == FactoryUser.id)
        .where(
            UserSession.token_sha256 == sha256(token.encode()).hexdigest(),
            UserSession.revoked_at.is_(None),
            UserSession.expires_at > now,
            FactoryUser.removed_at.is_(None),
        )
    )
    if mobile_only:
        statement = statement.where(UserSession.client == "mobile")
    match = (await db.execute(statement)).one_or_none()
    if match is None:
        return None
    user, session_id, last_used_at, client = match
    if session_is_idle(client, last_used_at, now):
        return None
    touch_cutoff = now - _TOUCH_INTERVAL
    if touch and last_used_at <= touch_cutoff:
        await db.execute(
            update(UserSession).where(
                UserSession.id == session_id,
                UserSession.revoked_at.is_(None),
                UserSession.last_used_at <= touch_cutoff,
            ).values(last_used_at=now)
        )
    return user, session_id


async def resolve_mobile_session_identity(db: AsyncSession, token: str) -> tuple[FactoryUser, int] | None:
    """Recognize a current mobile credential without recording activity on a denied request."""
    return await resolve_session_identity(db, token, _utc_now(), mobile_only=True, touch=False)


async def resolve_session(db: AsyncSession, token: str, now: datetime) -> FactoryUser | None:
    resolved = await resolve_session_identity(db, token, now)
    return resolved[0] if resolved is not None else None


async def revoke_user_sessions(db: AsyncSession, user_id: int, reason: str) -> int:
    """Revoke a user's sessions in the transaction that made the policy change."""
    from app.services import access_revocation

    revoked = await db.scalars(
        update(UserSession).where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
        .values(revoked_at=_utc_now()).returning(UserSession.id)
    )
    count = len(revoked.all())
    if count:
        access_revocation.recheck_after_commit(db, user_id=user_id)
    return count


async def revoke_session(db: AsyncSession, session_id: int, *, owner_id: int | None) -> bool:
    """Revoke a session by id, scoped to the owner unless an admin is acting."""
    from app.services import access_revocation

    statement = update(UserSession).where(UserSession.id == session_id)
    if owner_id is not None:
        statement = statement.where(UserSession.user_id == owner_id)
    user_id = await db.scalar(
        statement.values(revoked_at=func.coalesce(UserSession.revoked_at, _utc_now())).returning(UserSession.user_id)
    )
    if user_id is not None:
        access_revocation.recheck_after_commit(db, user_id=user_id)
    return user_id is not None
