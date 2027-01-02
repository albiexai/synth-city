"""GitHub OAuth exchange and admission for the browser sign-in flow."""

import base64
import hashlib
import hmac
import re
import secrets
from datetime import UTC, datetime
from time import time
from urllib.parse import urlencode

import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import DEFAULT_GITHUB_API_BASE_URL, settings
from app.models.database import FactoryUser, SigninAttempt
from app.services.factory_audit_service import record_event
from app.services.github_client import GithubClient, GithubClientResponseError, GithubUserProfile, github_client
from app.services.github_offline import github_signin_http_client as github_http_client
from app.services.github_offline import is_test_github_base
from app.services.team_directors_service import serialize_policy_write
from app.services.user_sessions import SessionClient, create_session

_STATE_KEY = secrets.token_bytes(32)
_STATE_TTL_SECONDS = 600
_VERIFIER = re.compile(r"[A-Za-z0-9_.~-]{43,128}")
_NONCE = re.compile(r"[A-Za-z0-9_-]{1,256}")
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_STATE_PAYLOAD = re.compile(r"[A-Za-z0-9_-]{1,512}")
_MISCONFIGURED = {"incorrect_client_credentials", "redirect_uri_mismatch", "unsupported_grant_type"}
# GitHub answers a code it rejects with HTTP 200 bad_verification_code, and a PKCE mismatch with HTTP 400 invalid_grant.
_CODE_INVALID = {"bad_verification_code", "invalid_grant"}


class SigninError(Exception):
    def __init__(self, status: int, code: str, github_error: str | None = None):
        super().__init__(code)
        self.status, self.code, self.github_error = status, code, github_error


def _base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def _state_signature(payload: str) -> str:
    return _base64url(hmac.digest(_STATE_KEY, payload.encode(), "sha256"))


def _redirect_uri() -> str:
    return settings.synth_city_public_url.rstrip("/") + "/auth/callback"


def start_web_signin(nonce: str, challenge: str, select_account: bool) -> dict[str, str]:
    if settings.test_instance and not is_test_github_base(settings.github_oauth_base_url, settings):
        raise SigninError(503, "signin_misconfigured")
    if not _NONCE.fullmatch(nonce) or not _CHALLENGE.fullmatch(challenge):
        raise SigninError(400, "github_state_invalid")
    payload = _base64url(f"{nonce}|{challenge}|{int(time()) + _STATE_TTL_SECONDS}".encode())
    state = f"{payload}.{_state_signature(payload)}"
    params = {
        "client_id": settings.github_oauth_client_id, "redirect_uri": _redirect_uri(),
        "scope": "", "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
    }
    if select_account:
        params["prompt"] = "select_account"
    authorize = settings.github_oauth_base_url.rstrip("/") + "/login/oauth/authorize"
    return {"authorize_url": f"{authorize}?{urlencode(params)}", "state": state}


def verify_web_state(state: str, verifier: str) -> int:
    payload, _, signature = state.partition(".")
    if (
        not _STATE_PAYLOAD.fullmatch(payload) or not _CHALLENGE.fullmatch(signature)
        or not _VERIFIER.fullmatch(verifier)
        or not hmac.compare_digest(_state_signature(payload), signature)
    ):
        raise SigninError(400, "github_state_invalid")
    _, challenge, expires = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode().split("|")
    if int(time()) >= int(expires) or not hmac.compare_digest(
        challenge, _base64url(hashlib.sha256(verifier.encode()).digest()),
    ):
        raise SigninError(400, "github_state_invalid")
    return int(expires)


async def consume_web_state(db: AsyncSession, state: str, expires: int) -> None:
    """#2280: a verified web state completes at most one sign-in; a replay is refused before any GitHub call."""
    try:
        async with db.begin():
            # Read the clock under the factory lock and refuse an expired state here, so the
            # cleanup below only removes consumptions that no later request can still use.
            await serialize_policy_write(db)
            now = datetime.now(UTC)
            if now.timestamp() >= expires:
                raise SigninError(400, "github_state_invalid")
            now = now.replace(tzinfo=None)
            await db.execute(delete(SigninAttempt).where(SigninAttempt.expires_at <= now))
            db.add(SigninAttempt(
                handle_sha256=hashlib.sha256(state.encode()).hexdigest(), flow="web", created_at=now,
                consumed_at=now, expires_at=datetime.fromtimestamp(expires, UTC).replace(tzinfo=None),
            ))
    except IntegrityError:
        raise SigninError(400, "github_state_invalid") from None


async def exchange_web_code(code: str, verifier: str) -> str:
    try:
        async with github_http_client(settings.github_oauth_base_url, settings) as client:
            response = await client.post(
                "/login/oauth/access_token", headers={"Accept": "application/json"}, data={
                    "client_id": settings.github_oauth_client_id,
                    "client_secret": settings.github_oauth_client_secret,
                    "redirect_uri": _redirect_uri(), "code": code, "code_verifier": verifier,
                },
            )
            data = response.json() if response.status_code == 400 else None
            # #2185: only a 400 invalid_grant is read; every other failure status stays unavailable.
            if not (isinstance(data, dict) and data.get("error") == "invalid_grant"):
                response.raise_for_status()
                data = response.json()
    except (httpx.HTTPError, ValueError):
        raise SigninError(502, "github_unavailable") from None
    if not isinstance(data, dict):
        raise SigninError(502, "github_unavailable")
    error = data.get("error")
    if isinstance(error, str) and error in _CODE_INVALID:
        raise SigninError(400, "github_code_invalid", error)
    if isinstance(error, str) and error in _MISCONFIGURED:
        raise SigninError(503, "signin_misconfigured", error)
    token = data.get("access_token")
    if error is not None or not isinstance(token, str) or not token.strip():
        raise SigninError(502, "github_unavailable")
    return token


async def lookup_github_login(login: str, expected_id: int | None = None) -> GithubUserProfile:
    try:
        profile = await github_client.get_user_profile(login=login)
    except (httpx.HTTPError, GithubClientResponseError):
        raise SigninError(502, "github_unavailable") from None
    if profile is None:
        raise SigninError(404, "github_login_not_found")
    if expected_id is not None and profile.github_user_id != expected_id:
        raise SigninError(409, "github_identity_changed")
    return profile


async def _oauth_user_profile(access_token: str) -> GithubUserProfile | None:
    if settings.test_instance and settings.github_api_base_url != DEFAULT_GITHUB_API_BASE_URL:
        async with github_http_client(settings.github_api_base_url, settings) as http:
            return await GithubClient(http=http, token="").get_user_profile(access_token=access_token)
    return await github_client.get_user_profile(access_token=access_token)


async def complete_signin(
    db: AsyncSession, github_access_token: str, client: SessionClient, ua: str | None, *, remember: bool = False,
    supervisor_control: bool = False,
) -> tuple[str, FactoryUser]:
    try:
        profile = await _oauth_user_profile(github_access_token)
    except (httpx.HTTPError, GithubClientResponseError):
        raise SigninError(502, "github_unavailable") from None
    if profile is None:
        raise SigninError(502, "github_unavailable")

    await serialize_policy_write(db)
    user = await db.scalar(select(FactoryUser).where(FactoryUser.github_user_id == profile.github_user_id))
    login_owner = await db.scalar(select(FactoryUser).where(
        func.lower(FactoryUser.github_login) == profile.login.lower(), FactoryUser.removed_at.is_(None),
    ))
    if user is None and login_owner is not None and login_owner.github_user_id is None:
        user = login_owner
        user.github_user_id = profile.github_user_id
    if user is None or user.removed_at is not None:
        raise SigninError(403, "not_admitted")

    now = datetime.now(UTC).replace(tzinfo=None)
    actor = {"actor_kind": "user", "actor_user_id": user.id, "via": "api"}
    if login_owner is None or login_owner.id == user.id:
        user.github_login = profile.login
    else:
        await record_event(
            db, event_kind="github_login_conflict", source="github_signin", occurred_at=now,
            actor=actor, sanitized_reason=(
                f"GitHub login '{profile.login}' is stored on user {login_owner.id} "
                f"while user {user.id} signed in by pinned ID."
            ),
        )
    user.github_avatar_url = profile.avatar_url
    user.last_signed_in_at = now
    await db.flush()
    token = await create_session(
        db, user.id, client, ua, remember=remember, supervisor_control=supervisor_control,
    )
    await record_event(
        db, event_kind="user_signin", source="github_signin", occurred_at=now,
        actor=actor,
        action_outcome="applied", sanitized_reason=f"client={client}",
    )
    return token, user
