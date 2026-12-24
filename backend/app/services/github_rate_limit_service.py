"""Observe GitHub REST and GraphQL rate limits and pause requests sharing a credential."""
from __future__ import annotations

import json
import logging
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from typing import Literal

import httpx

from app.config import settings
from app.services.work_item_states import DONE_STATUSES

logger = logging.getLogger(__name__)

GITHUB_RATE_LIMITED = "github_rate_limited"
_FALLBACK = timedelta(minutes=1)
_MAX_OBSERVATIONS = 256  # up to two resources for each credential
_MAX_ERROR_JSON_BYTES = 8192

Resource = Literal["core", "graphql"]


def _unsigned(value: str | None) -> int | None:
    if value and len(value) <= 18 and value.isascii() and value.isdecimal():
        return int(value)
    return None


def _reset_time(value: str | None) -> datetime | None:
    epoch = _unsigned(value)
    if epoch is not None:
        try:
            return datetime.fromtimestamp(epoch, timezone.utc)
        except (OverflowError, OSError, ValueError):
            pass
    return None


def _retry_time(value: str | None, now: datetime) -> datetime | None:
    if not value:
        return None
    try:
        delay = _unsigned(value)
        if delay is not None:
            return now + timedelta(seconds=delay)
        retry = parsedate_to_datetime(value)
        return retry.astimezone(timezone.utc) if retry.tzinfo is not None else None
    except (OverflowError, TypeError, ValueError):
        return None


def _resource(request: httpx.Request) -> Resource | None:
    """The GitHub limit that a request uses, or None when no limit is observed for it."""
    if (request.url.scheme != "https" or request.url.host != "api.github.com"
            or request.url.port not in (None, 443)):
        return None
    if request.url.path != "/graphql":
        return "core"
    return "graphql" if request.method == "POST" else None


def _is_observed_response(response: httpx.Response) -> bool:
    resource = _resource(response.request)
    return resource is not None and response.headers.get("x-ratelimit-resource", resource) == resource


def _error_rows(payload: dict) -> list[dict]:
    errors = payload.get("errors")
    return [error for error in errors if isinstance(error, dict)] if isinstance(errors, list) else []


def _reports_secondary_limit(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    messages = [source.get("message") for source in (payload, *_error_rows(payload))]
    return any(isinstance(message, str)
               and message.partition(".")[0].strip().casefold() == "you have exceeded a secondary rate limit"
               for message in messages)


def _body_reports_secondary_limit(body: bytes) -> bool:
    if len(body) > _MAX_ERROR_JSON_BYTES:
        return False
    try:
        return _reports_secondary_limit(json.loads(body))
    except (ValueError, RecursionError):
        return False


def _has_secondary_limit_message(response: httpx.Response) -> bool:
    # Inspect bytes HTTPX already read. Streaming callers own their response body.
    try:
        return _body_reports_secondary_limit(response.content)
    except httpx.ResponseNotRead:
        return False


async def _read_refused_body(response: httpx.Response) -> bytes:
    """Read the inspected size of a refusal. No caller receives this response, so no caller owns its body."""
    body = bytearray()
    try:
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > _MAX_ERROR_JSON_BYTES:
                break
    except (httpx.HTTPError, httpx.StreamError):
        return b""
    return bytes(body)


@dataclass(frozen=True)
class Quota:
    limit: int
    remaining: int
    reset_at: datetime


@dataclass(frozen=True)
class _Observation:
    limit: int | None
    remaining: int | None
    reset_at: datetime | None
    retry_at: datetime | None
    observed_at: datetime
    history_resets: dict[str, tuple[datetime, datetime]] = field(default_factory=dict)


class GithubRateLimited(httpx.HTTPStatusError):
    """A quota refusal, including an unsent request during a known cooldown."""

    def __init__(self, retry_at: datetime, request: httpx.Request, response: httpx.Response | None = None):
        self.retry_at = retry_at
        super().__init__(f"{GITHUB_RATE_LIMITED}: retry after {retry_at.isoformat()}", request=request,
                         response=response if response is not None else httpx.Response(429, request=request))


class GithubRateLimitService:
    def __init__(self, now=None, *, window_observer: Callable[[str, datetime, datetime, datetime], None] | None = None):
        self.window_observer = window_observer
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._observations: OrderedDict[tuple[bytes, Resource], _Observation] = OrderedDict()

    @staticmethod
    def _key(authorization: str | None, resource: Resource = "core") -> tuple[bytes, Resource]:
        # Keys stay in memory and are never part of the error or public observation.
        return sha256((authorization or "").encode()).digest(), resource

    def install(self, client: httpx.AsyncClient) -> None:
        for event, hook in (("request", self._before_request), ("response", self._after_response)):
            if hook not in client.event_hooks[event]:
                client.event_hooks[event].append(hook)

    def require_available(
        self, authorization: str | None, request: httpx.Request | None = None, *, resource: Resource = "core",
    ) -> None:
        observation = self._observations.get(self._key(authorization, resource))
        if observation and observation.retry_at and self._now() < observation.retry_at:
            raise GithubRateLimited(observation.retry_at, request or httpx.Request("GET", "https://api.github.com/"))

    def quota(self, authorization: str | None, *, resource: Resource = "core") -> Quota | None:
        """The last observed primary quota, or None (unknown) without one or after its reset."""
        observation = self._observations.get(self._key(authorization, resource))
        if (observation is None or observation.limit is None or observation.remaining is None
                or observation.reset_at is None or observation.reset_at <= self._now()):
            return None
        return Quota(observation.limit, observation.remaining, observation.reset_at)

    async def _before_request(self, request: httpx.Request) -> None:
        resource = _resource(request)
        if resource is not None:
            self.require_available(request.headers.get("authorization"), request, resource=resource)

    async def _after_response(self, response: httpx.Response) -> None:
        if not _is_observed_response(response):
            return
        try:
            self._observe_response(response)
        except GithubRateLimited:
            # The headers name only the primary limit, and its pause is stored. The body can still name a secondary one.
            headers = response.headers
            if (_unsigned(headers.get("x-ratelimit-remaining")) == 0
                    and _retry_time(headers.get("retry-after"), self._now()) is None
                    and _body_reports_secondary_limit(await _read_refused_body(response))):
                self._observe_response(response, message_rate_error=True)
            raise

    def raise_for_status(self, response: httpx.Response) -> None:
        if (response.status_code == 403 and _is_observed_response(response)
                and _has_secondary_limit_message(response)):
            self._observe_response(response, message_rate_error=True)
        response.raise_for_status()

    def raise_for_graphql_limit(self, response: httpx.Response, body: dict) -> None:
        """Observe a limit that GitHub reports in the body of an HTTP 200 GraphQL answer."""
        if _reports_secondary_limit(body):
            self._observe_response(response, message_rate_error=True)
        elif any(row.get("type") == "RATE_LIMITED" for row in _error_rows(body)):
            self._observe_response(response, graphql_exhausted=True)

    def _observe_response(
        self, response: httpx.Response, *, message_rate_error: bool = False, graphql_exhausted: bool = False,
    ) -> None:
        request = response.request
        resource = _resource(request) or "core"
        now = self._now()
        limit = _unsigned(response.headers.get("x-ratelimit-limit"))
        remaining = 0 if graphql_exhausted else _unsigned(response.headers.get("x-ratelimit-remaining"))
        reset_at = _reset_time(response.headers.get("x-ratelimit-reset"))
        retry_after = _retry_time(response.headers.get("retry-after"), now)
        rate_error = message_rate_error or graphql_exhausted or response.status_code == 429 or (
            response.status_code == 403 and (remaining == 0 or retry_after is not None))
        exhausted = remaining == 0 and (rate_error or response.is_success)
        if remaining is None and not rate_error:
            return
        retry_at = None
        if exhausted or rate_error:
            deadlines = (reset_at if exhausted else None, retry_after if rate_error else None)
            deadline = max((when for when in deadlines if when is not None), default=now + _FALLBACK)
            if deadline > now:
                retry_at = deadline
        # A secondary limit stops both resources. A primary limit stops only its own.
        shared_retry_at = None
        if rate_error and (message_rate_error or not exhausted or retry_after is not None):
            shared_deadline = retry_after or now + _FALLBACK
            if shared_deadline > now:
                shared_retry_at = shared_deadline
                retry_at = max(retry_at or shared_deadline, shared_deadline)

        authorization = request.headers.get("authorization")
        key, core_key = self._key(authorization, resource), self._key(authorization)
        previous, core = self._observations.get(key), self._observations.get(core_key)
        # The history holds the time in which REST was stopped, so its state stays with the core resource.
        history_resets = dict(core.history_resets) if core else {}
        rest_retry_at = retry_at if resource == "core" else shared_retry_at
        if self.window_observer is not None and rest_retry_at is not None:
            source = "core" if exhausted and resource == "core" else "secondary"
            future_reset = reset_at if source == "core" and reset_at is not None and reset_at > now else None
            history_reset = future_reset or rest_retry_at
            prior = history_resets.get(source)
            prior_reset = prior[1] if prior else None
            active = prior_reset is not None and prior_reset > now
            new_deadline = prior_reset is not None and history_reset > prior_reset
            # Keep equal deadlines once. A later secondary deadline adds only its extension.
            if not active or (new_deadline and (source == "secondary" or future_reset is not None)):
                history_start, window_reset = now, history_reset
                if source == "secondary" and prior is not None and active:
                    window_reset, history_start = prior
                try:
                    self.window_observer(source, history_start, history_reset, window_reset)
                except Exception as exc:
                    logger.warning("github_rate_limit_history_enqueue_failed error_type=%s", type(exc).__name__)
                else:
                    history_resets[source] = (window_reset, history_reset)
        observed_at = now
        if previous and previous.retry_at and previous.retry_at > now:
            # A response from a request already in flight cannot shorten an observed pause.
            retry_at = max(previous.retry_at, retry_at) if retry_at else previous.retry_at
        # The limit, the remaining count and the reset time always come from one window.
        if previous and previous.reset_at is not None:
            if (previous.reset_at > now) if reset_at is None else (reset_at < previous.reset_at):
                # Quota headers can arrive out of order across requests and reset windows. Without a reset
                # time an answer does not name its window, so it changes no quota field of a current one.
                limit, remaining = previous.limit, previous.remaining
                reset_at, observed_at = previous.reset_at, previous.observed_at
            elif reset_at == previous.reset_at:
                if remaining is None or (previous.remaining is not None and previous.remaining <= remaining):
                    limit = limit if previous.limit is None else previous.limit
                    remaining, observed_at = previous.remaining, previous.observed_at
                elif limit is None:
                    limit = previous.limit
        self._observations[key] = _Observation(limit, remaining, reset_at, retry_at, observed_at, history_resets)
        self._observations.move_to_end(key)
        if shared_retry_at is not None:
            other_key = self._key(authorization, "graphql" if resource == "core" else "core")
            other = self._observations.get(other_key) or _Observation(None, None, None, None, now)
            self._observations[other_key] = replace(
                other, retry_at=max(other.retry_at or shared_retry_at, shared_retry_at), history_resets=history_resets,
            )
            self._observations.move_to_end(other_key)
        overflow = len(self._observations) - _MAX_OBSERVATIONS
        if overflow > 0:
            # Only evict quota observations without a live pause. All live pauses survive until their deadline.
            evictable = [candidate for candidate, value in self._observations.items()
                         if value.retry_at is None or value.retry_at <= now]
            for candidate in evictable[:overflow]:
                del self._observations[candidate]
        if rate_error:
            raise GithubRateLimited(retry_at or now, request, response)

    def polling_status(self) -> dict | None:
        token = settings.github_token
        observation = self._observations.get(self._key(f"Bearer {token}" if token else None))
        if observation is None:
            return None
        now = self._now()
        retry_at = observation.retry_at if observation.retry_at and observation.retry_at > now else None
        window_expired = observation.reset_at is not None and observation.reset_at <= now
        if retry_at is None and (window_expired or observation.remaining in (None, 0)):
            return None
        return {
            "reason": GITHUB_RATE_LIMITED if retry_at else None,
            "remaining": None if window_expired else observation.remaining,
            "reset_at": observation.reset_at.isoformat() if observation.reset_at else None,
            "retry_at": retry_at.isoformat() if retry_at else None,
            "observed_at": observation.observed_at.isoformat(),
        }

    def work_item_note(self, dispatch_status: str, note: str | None) -> str | None:
        quota = self.polling_status()
        if dispatch_status in DONE_STATUSES or not quota or not quota["reason"]:
            return note
        pause = f"{GITHUB_RATE_LIMITED}: GitHub polling paused until {quota['retry_at']}"
        return f"{note} · {pause}" if note else pause


github_rate_limit_service = GithubRateLimitService()
