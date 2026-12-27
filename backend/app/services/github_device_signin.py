"""Start and poll short-lived GitHub device authorizations."""

import logging
import re
from asyncio import CancelledError, ensure_future, shield, timeout
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import token_urlsafe
from time import monotonic
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.database import FactoryUser, SigninAttempt
from app.services.factory_audit_service import record_observation
from app.services.github_offline import github_signin_http_client as github_http_client
from app.services.github_offline import is_test_github_base
from app.services.github_signin import SigninError, complete_signin
from app.services.team_directors_service import serialize_policy_write
from app.services.user_sessions import DeviceClient

logger = logging.getLogger(__name__)
_HANDLE = re.compile(r"[A-Za-z0-9_-]{43}")
_DEVICE_CLIENTS = ("device", "mobile")
_MAX_ATTEMPTS = 200
_MAX_SECONDS = 2**31 - 1
_GITHUB_TIMEOUT = 30
_START_RESERVATION = timedelta(minutes=1)
_DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
_TERMINAL_ERRORS = {
    "expired_token": (410, "expired_token"),
    "access_denied": (403, "access_denied"),
    "bad_verification_code": (400, "github_code_invalid"),
    "device_flow_disabled": (503, "signin_misconfigured"),
    "incorrect_client_credentials": (503, "signin_misconfigured"),
    "redirect_uri_mismatch": (503, "signin_misconfigured"),
    "unsupported_grant_type": (503, "signin_misconfigured"),
}


@dataclass
class _StartBucket:
    updated_at: float
    minute: float = 5
    hour: float = 30


class SigninStartLimiter:
    """Limit public sign-in starts per client address."""

    def __init__(self, per_minute: int = 5, per_hour: int = 30):
        self.per_minute, self.per_hour = per_minute, per_hour
        self.buckets: dict[str, _StartBucket] = {}
        self.last_pruned = 0.0

    def acquire(self, address: str) -> None:
        now = monotonic()
        if now - self.last_pruned >= 60:
            self.buckets = {
                key: bucket for key, bucket in self.buckets.items()
                if now - bucket.updated_at < 3600
            }
            self.last_pruned = now
        bucket = self.buckets.setdefault(address, _StartBucket(now, self.per_minute, self.per_hour))
        elapsed = now - bucket.updated_at
        bucket.minute = min(self.per_minute, bucket.minute + elapsed * self.per_minute / 60)
        bucket.hour = min(self.per_hour, bucket.hour + elapsed * self.per_hour / 3600)
        bucket.updated_at = now
        if bucket.minute < 1 or bucket.hour < 1:
            raise SigninError(429, "too_many_signin_attempts")
        bucket.minute -= 1
        bucket.hour -= 1


_start_limiter = SigninStartLimiter()


def check_device_start_rate_limit(address: str) -> None:
    _start_limiter.acquire(address)


@dataclass(frozen=True)
class DeviceProgress:
    status: Literal["pending", "slow_down"]
    interval_seconds: int | None = None


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _seconds(value) -> bool:
    return type(value) is int and 0 < value <= _MAX_SECONDS


async def _github_post(path: str, fields: dict[str, str]) -> dict:
    try:
        async with timeout(_GITHUB_TIMEOUT):
            async with github_http_client(settings.github_oauth_base_url, settings) as client:
                response = await client.post(
                    path, data={"client_id": settings.github_oauth_client_id, **fields},
                    headers={"Accept": "application/json"},
                )
            if not response.is_client_error:
                response.raise_for_status()
            data = response.json()
    except (httpx.HTTPError, TimeoutError, ValueError):
        raise SigninError(502, "github_unavailable") from None
    if not isinstance(data, dict) or response.is_client_error and not isinstance(data.get("error"), str):
        raise SigninError(502, "github_unavailable")
    return data


def _provider_error(error) -> SigninError:
    if isinstance(error, str) and error in _TERMINAL_ERRORS:
        status, code = _TERMINAL_ERRORS[error]
        return SigninError(status, code, error)
    return SigninError(502, "github_unavailable")


async def _audit_refusal(db: AsyncSession, error: SigninError) -> None:
    reason = f"client=device {error.code}"
    if error.github_error and error.github_error != error.code:
        reason += f": {error.github_error}"
    await record_observation(
        db, event_kind="user_signin", source="github_signin", occurred_at=datetime.now(UTC),
        actor={"actor_kind": "anonymous", "via": "api"},
        action_outcome="rejected", sanitized_reason=reason,
    )


async def _reserve_start(
    db: AsyncSession, handle_hash: str, client: DeviceClient, supervisor_control: bool = False,
) -> None:
    async with db.begin():
        # Use the existing factory lock to serialize the count and insert.
        # Commit the reservation before calling GitHub.
        await serialize_policy_write(db)
        now = _utc_now()
        await db.execute(delete(SigninAttempt).where(SigninAttempt.expires_at <= now))
        count = await db.scalar(select(func.count()).select_from(SigninAttempt).where(
            SigninAttempt.flow.in_(_DEVICE_CLIENTS), SigninAttempt.consumed_at.is_(None),
        ))
        if count < _MAX_ATTEMPTS:
            db.add(SigninAttempt(
                handle_sha256=handle_hash, flow=client, created_at=now,
                expires_at=now + _START_RESERVATION, supervisor_control=supervisor_control,
            ))
    if count >= _MAX_ATTEMPTS:
        raise SigninError(429, "too_many_signin_attempts")


async def start_device_signin(
    db: AsyncSession, *, client: DeviceClient = "device", supervisor_control: bool = False,
) -> dict[str, str | int]:
    handle = token_urlsafe(32)
    handle_hash = sha256(handle.encode()).hexdigest()
    await _reserve_start(db, handle_hash, client, supervisor_control)
    try:
        data = await _github_post("/login/device/code", {"scope": ""})
        if data.get("error") is not None:
            raise _provider_error(data["error"])
        device_code, user_code, uri = (data.get(field) for field in ("device_code", "user_code", "verification_uri"))
        interval, expires_in = data.get("interval"), data.get("expires_in")
        if (
            not isinstance(device_code, str) or not device_code.strip()
            or not isinstance(user_code, str) or not user_code.strip()
            or not isinstance(uri, str) or not _seconds(interval) or not _seconds(expires_in)
        ):
            raise SigninError(502, "github_unavailable")
        try:
            verification = urlsplit(uri)
        except ValueError:
            raise SigninError(502, "github_unavailable") from None
        local_fixture = is_test_github_base(settings.github_oauth_base_url, settings) and (
            uri == settings.github_oauth_base_url.rstrip("/") + "/login/device"
        )
        if (
            (verification.scheme != "https" and not local_fixture)
            or not verification.hostname or verification.username is not None
        ):
            raise SigninError(502, "github_unavailable")
        now = _utc_now()
        async with db.begin():
            stored = await db.scalar(update(SigninAttempt).where(
                SigninAttempt.handle_sha256 == handle_hash, SigninAttempt.expires_at > now,
            ).values(
                device_code=device_code, interval_seconds=interval, expires_at=now + timedelta(seconds=expires_in),
            ).returning(SigninAttempt.id))
            if stored is None:
                raise SigninError(502, "github_unavailable")
    except SigninError as error:
        async with db.begin():
            await db.execute(delete(SigninAttempt).where(SigninAttempt.handle_sha256 == handle_hash))
        await _audit_refusal(db, error)
        raise

    return {"user_code": user_code, "verification_uri": uri, "handle": handle,
            "interval": interval, "expires_in": expires_in}


async def _claim_poll(db: AsyncSession, handle_hash: str) -> tuple[str, int, DeviceClient, bool]:
    # #2280: an unknown, used or expired handle is refused before the factory write lock is taken.
    async with db.begin():
        live = await db.scalar(select(SigninAttempt.id).where(
            SigninAttempt.handle_sha256 == handle_hash, SigninAttempt.flow.in_(_DEVICE_CLIENTS),
            SigninAttempt.consumed_at.is_(None), SigninAttempt.expires_at > _utc_now(),
        ))
    if live is None:
        raise SigninError(400, "github_state_invalid")
    async with db.begin():
        await serialize_policy_write(db)
        attempt = await db.scalar(select(SigninAttempt).where(
            SigninAttempt.handle_sha256 == handle_hash, SigninAttempt.flow.in_(_DEVICE_CLIENTS),
        ))
        now = _utc_now()
        if attempt is None or attempt.consumed_at is not None or attempt.expires_at <= now:
            raise SigninError(400, "github_state_invalid")
        interval = attempt.interval_seconds
        if interval is None:
            raise SigninError(400, "github_state_invalid")
        if attempt.device_code is None or (
            attempt.last_polled_at is not None and now < attempt.last_polled_at + timedelta(seconds=interval)
        ):
            raise SigninError(429, "slow_down")
        # A second worker cannot send this code while the poll is in flight.
        # Restore it only when the provider permits another poll.
        device_code = attempt.device_code
        client = "mobile" if attempt.flow == "mobile" else "device"
        supervisor_control = attempt.supervisor_control
        attempt.device_code = None
        attempt.last_polled_at = now
    return device_code, interval, client, supervisor_control


async def _poll_github(device_code: str, interval: int) -> DeviceProgress | str:
    data = await _github_post(
        "/login/oauth/access_token", {"device_code": device_code, "grant_type": _DEVICE_GRANT},
    )
    error = data.get("error")
    if error == "authorization_pending":
        return DeviceProgress("pending")
    if error == "slow_down":
        raised = data.get("interval")
        if not _seconds(raised) or raised <= interval:
            raised = min(interval + 5, _MAX_SECONDS)
        return DeviceProgress("slow_down", raised)
    if error is not None:
        raise _provider_error(error)
    token = data.get("access_token")
    if not isinstance(token, str) or not token.strip():
        raise SigninError(502, "github_unavailable")
    return token


async def _settle_poll(
    db: AsyncSession, handle_hash: str, device_code: str | None, interval: int,
) -> int | None:
    now = _utc_now()
    return await db.scalar(update(SigninAttempt).where(
        SigninAttempt.handle_sha256 == handle_hash, SigninAttempt.consumed_at.is_(None),
        SigninAttempt.device_code.is_(None), SigninAttempt.expires_at > now,
    ).values(device_code=device_code, interval_seconds=interval,
             consumed_at=now if device_code is None else None).returning(SigninAttempt.id))


async def poll_device_signin(
    db: AsyncSession, handle: str, ua: str | None,
) -> DeviceProgress | tuple[str, FactoryUser]:
    if not _HANDLE.fullmatch(handle):
        raise SigninError(400, "github_state_invalid")
    handle_hash = sha256(handle.encode()).hexdigest()
    device_code, interval, client, supervisor_control = await _claim_poll(db, handle_hash)
    reusable_code = device_code
    try:
        outcome = await _poll_github(device_code, interval)
        if isinstance(outcome, DeviceProgress):
            interval = outcome.interval_seconds or interval
            result = outcome
        else:
            reusable_code = None
            result = await complete_signin(db, outcome, client, ua, supervisor_control=supervisor_control)
        if await _settle_poll(db, handle_hash, reusable_code, interval) is None:
            raise SigninError(400, "github_state_invalid")
        await db.commit()
    except SigninError as error:
        if error.github_error in _TERMINAL_ERRORS:
            reusable_code = None
        await _finish_settlement(_settle_failed_poll(db, handle_hash, reusable_code, interval, error))
        raise
    except Exception:
        # #2280: any other failure settles the attempt too, so it is never left claimed until it expires.
        await _finish_settlement(_settle_failed_poll(db, handle_hash, reusable_code, interval))
        raise
    except CancelledError:
        # #2280: GitHub may already have granted the code, so a cancelled poll ends the attempt.
        await _finish_settlement(_settle_cancelled_poll(db, handle_hash, interval))
        raise
    return result


async def _finish_settlement(settlement: Coroutine[Any, Any, None]) -> None:
    # #2297: a settlement finishes even if the task is cancelled meanwhile; the cancellation
    # then propagates, so a failed or cancelled poll never leaves its attempt claimed.
    settling = ensure_future(settlement)
    cancelled = False
    while not settling.done():
        try:
            await shield(settling)
        except CancelledError:
            cancelled = True
    if cancelled:
        raise CancelledError
    settling.result()


async def _settle_failed_poll(
    db: AsyncSession, handle_hash: str, device_code: str | None, interval: int,
    refusal: SigninError | None = None,
) -> None:
    await db.rollback()
    async with db.begin():
        await _settle_poll(db, handle_hash, device_code, interval)
    if refusal is not None:
        await _audit_refusal(db, refusal)


async def _settle_cancelled_poll(db: AsyncSession, handle_hash: str, interval: int) -> None:
    try:
        await _settle_failed_poll(db, handle_hash, None, interval)
    except Exception:
        logger.warning("Could not settle a cancelled device sign-in poll", exc_info=True)
