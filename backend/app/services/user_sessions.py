"""Create, resolve and revoke opaque user sessions."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from secrets import token_urlsafe
from typing import Literal

from sqlalchemy import func, insert, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import BUILT_IN_SESSION_LIMITS, Settings, settings
from app.models.database import FactoryUser, UserSession
from app.services.github_offline import is_test_github_base
from app.services.public_url import public_https_url

USER_SESSION_HEADER = "x-synth-city-user-session"
DeviceClient = Literal["device", "mobile"]
SessionClient = Literal["browser", "device", "mobile"]
SignInMethod = Literal["github", "local"]
_TOUCH_INTERVAL = timedelta(minutes=5)
_REMEMBERED_HOURS = {"github": 7 * 24, "local": 30 * 24}
# Select these for session_has_ended. Columns are read again each time; a loaded UserSession object can be old.
SESSION_END_COLUMNS = (
    UserSession.client, UserSession.sign_in_method, UserSession.remembered,
    UserSession.last_used_at, UserSession.expires_at, UserSession.revoked_at,
)


@dataclass(frozen=True)
class ResolvedSession:
    user: FactoryUser
    session_id: int
    method: SignInMethod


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
    """Do the v4.7 rules apply? Always. SI-D8 deletes this function."""
    return True


def signin_enabled() -> bool:
    """Must a person sign in? Always. SI-D8 deletes this function."""
    return True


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


def browser_session_limits(remembered: bool, method: SignInMethod) -> tuple[int, int | None]:
    """The longest life in hours, and the idle limit in minutes or None. A set limit also shortens a remembered session."""
    max_hours, idle_minutes = settings.user_session_max_hours, settings.user_session_idle_minutes
    if remembered and required_signin():
        own_hours = _REMEMBERED_HOURS[method]
        return own_hours if max_hours is None else min(own_hours, max_hours), idle_minutes
    return (
        BUILT_IN_SESSION_LIMITS["user_session_max_hours"] if max_hours is None else max_hours,
        BUILT_IN_SESSION_LIMITS["user_session_idle_minutes"] if idle_minutes is None else idle_minutes,
    )


def session_has_ended(row, now: datetime) -> bool:
    """The one end rule: revoked, past its end, or idle. The row has SESSION_END_COLUMNS, and now is naive UTC."""
    if row.revoked_at is not None or row.expires_at <= now:
        return True
    if row.client == "mobile":
        idle_minutes = settings.mobile_session_idle_minutes
    else:
        _, idle_minutes = browser_session_limits(row.remembered, row.sign_in_method)
    return idle_minutes is not None and row.last_used_at < now - timedelta(minutes=idle_minutes)


async def live_session_method(db: AsyncSession, session_id: int | None, user_id: int | None) -> SignInMethod | None:
    """How this user's session was made, or None when it has ended."""
    session = (await db.execute(
        select(*SESSION_END_COLUMNS).where(UserSession.id == session_id, UserSession.user_id == user_id)
    )).one_or_none()
    return None if session is None or session_has_ended(session, _utc_now()) else session.sign_in_method


def _token_digest(token: str, method: SignInMethod) -> str:
    """The stored form of a token. v4.6 compares 64 hex characters, so no header can match a local session there."""
    digest = sha256(token.encode()).hexdigest()
    return digest if method == "github" else f"local:{digest[:58]}"


async def create_session(
    db: AsyncSession, user_id: int, client: SessionClient, user_agent: str | None,
    *, method: SignInMethod = "github", remember: bool = False,
) -> str:
    """Create the row and return the newly generated token once."""
    remember = remember and required_signin()
    if remember and client != "browser":
        raise ValueError("Only a browser session can be remembered")
    token = token_urlsafe(32)
    now = _utc_now()
    hours = settings.mobile_session_max_hours if client == "mobile" else browser_session_limits(remember, method)[0]
    if client == "device":
        hours = min(hours, 24)
    # Serialize issue and removal on the same user. PostgreSQL takes a row
    # lock, and SQLite serializes writers for the INSERT SELECT statement.
    values = select(
        FactoryUser.id, literal(_token_digest(token, method)), literal(client),
        literal(now), literal(now), literal(now + timedelta(hours=hours)),
        literal(user_agent[:200] if user_agent is not None else None), literal(method), literal(remember),
    ).where(FactoryUser.id == user_id, FactoryUser.removed_at.is_(None)).with_for_update()
    created = await db.scalar(insert(UserSession).from_select(
        ["user_id", "token_sha256", "client", "created_at", "last_used_at", "expires_at", "user_agent",
         "sign_in_method", "remembered"], values,
    ).returning(UserSession.id))
    if created is None:
        raise ValueError("Cannot create a session for an inactive user")
    return token


async def resolve_session_identity(
    db: AsyncSession, token: str, now: datetime, *,
    mobile_only: bool = False, touch: bool = True, touch_local: bool = True,
) -> ResolvedSession | None:
    """Resolve an active user and the session row that authenticated them.

    ``touch_local=False`` leaves the last use of a local session as it is. Other sessions ignore it.
    """
    if not token:
        return None
    if now.tzinfo is not None:
        now = now.astimezone(timezone.utc).replace(tzinfo=None)
    methods: tuple[SignInMethod, ...] = ("github", "local") if required_signin() else ("github",)
    method_of = {_token_digest(token, method): method for method in methods}
    statement = (
        select(FactoryUser, UserSession.id, UserSession.token_sha256, *SESSION_END_COLUMNS)
        .join(UserSession, UserSession.user_id == FactoryUser.id)
        .where(UserSession.token_sha256.in_(method_of), FactoryUser.removed_at.is_(None))
    )
    if mobile_only:
        statement = statement.where(UserSession.client == "mobile")
    match = (await db.execute(statement)).one_or_none()
    if match is None:
        return None
    method = method_of[match.token_sha256]
    if match.sign_in_method != method:
        return None
    if session_has_ended(match, now):
        return None
    touch_cutoff = now - _TOUCH_INTERVAL
    if touch and (touch_local or method != "local") and match.last_used_at <= touch_cutoff:
        await db.execute(
            update(UserSession).where(
                UserSession.id == match.id,
                UserSession.revoked_at.is_(None),
                UserSession.last_used_at <= touch_cutoff,
            ).values(last_used_at=now)
        )
    return ResolvedSession(match.FactoryUser, match.id, method)


async def resolve_mobile_session_identity(db: AsyncSession, token: str) -> ResolvedSession | None:
    """Recognize a current mobile credential without recording activity on a denied request."""
    return await resolve_session_identity(db, token, _utc_now(), mobile_only=True, touch=False)


async def resolve_session(db: AsyncSession, token: str, now: datetime) -> FactoryUser | None:
    resolved = await resolve_session_identity(db, token, now)
    return resolved.user if resolved is not None else None


async def revoke_user_sessions(
    db: AsyncSession, user_id: int, reason: str, *, keep_session_id: int | None = None,
) -> int:
    """Revoke a user's sessions in the transaction that made the policy change."""
    from app.services import access_revocation

    statement = update(UserSession).where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
    if keep_session_id is not None:
        statement = statement.where(UserSession.id != keep_session_id)
    revoked = await db.scalars(statement.values(revoked_at=_utc_now()).returning(UserSession.id))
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
