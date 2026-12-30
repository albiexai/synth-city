"""Apply mobile HTTP restrictions before request validation and route authority."""

import re
from contextlib import asynccontextmanager, nullcontext
from typing import Literal

from starlette._utils import get_route_path
from starlette.datastructures import Headers, QueryParams
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app import database
from app.services.supervisor_caller import SESSION_HEADER
from app.services.user_sessions import USER_SESSION_HEADER, ResolvedSession, resolve_mobile_session_identity

MOBILE_WRITE_EXEMPTIONS = frozenset({("POST", "/auth/sign-out")})
# #2731: writes for a phone whose owner agreed to control at sign-in. The whole path must match, with digits as the id.
# The session service still checks that the Supervisor is the caller's own.
SUPERVISOR_CONTROL_WRITES = (
    ("POST", re.compile(r"/supervisor-sessions")),
    ("POST", re.compile(r"/supervisor-sessions/[0-9]+/(?:stop|restart)")),
)
# A control request carries the phone session and nothing else: a valid operator key would decide in its place.
_OTHER_CREDENTIALS = (
    "authorization", "x-synth-city-operator-token", "x-synth-city-session-token", "x-synth-city-proposed-session-token",
)
Decision = Literal["allowed", "needs_control", "refused"]
_READ_METHODS = frozenset({"GET", "HEAD"})
_TICKET_PATHS = frozenset({"/agent-bridge/token", "/cc-bridge/token"})
_SUPERVISOR_TICKET = re.compile(r"/supervisor-sessions/[^/]+/terminal-ticket")


async def _current_mobile_session(scope: Scope, token: str) -> ResolvedSession | None:
    overrides = getattr(scope.get("app"), "dependency_overrides", {})
    provider = overrides.get(database.get_db)
    connection = database.AsyncSessionLocal() if provider is None else asynccontextmanager(provider)()
    async with connection as db:
        # A mounted dependency may lend a session with an existing transaction.
        transaction = nullcontext() if db.in_transaction() else db.begin()
        with db.no_autoflush:
            async with transaction:
                return await resolve_mobile_session_identity(db, token)


class MobileSessionAuthority:
    def __init__(self, app: ASGIApp, api_prefix: str):
        self.app = app
        self.api_prefix = api_prefix

    def _restricted(self, scope: Scope) -> Decision:
        """What a phone session may do with this request, before anything is known about the session."""
        path = get_route_path(scope)
        relative = path.removeprefix(self.api_prefix) if path.startswith(f"{self.api_prefix}/") else None
        method = scope["method"]
        if method not in _READ_METHODS:
            if (method, relative) in MOBILE_WRITE_EXEMPTIONS:
                return "allowed"
            if relative is not None and any(
                method == write and pattern.fullmatch(relative) for write, pattern in SUPERVISOR_CONTROL_WRITES
            ):
                return "needs_control"
            return "refused"
        purpose = QueryParams(scope["query_string"]).get("purpose")
        # The ticket rule covers every id that the route may accept, not only digits.
        if relative is not None and _SUPERVISOR_TICKET.fullmatch(relative):
            if purpose == "type":
                return "needs_control"
            return "allowed" if purpose in (None, "watch") else "refused"
        return "refused" if relative in _TICKET_PATHS and purpose not in (None, "readonly") else "allowed"

    async def _refusal(self, scope: Scope) -> str | None:
        headers = Headers(scope=scope)
        token = headers.get(USER_SESSION_HEADER)
        decision = self._restricted(scope)
        if not token or decision == "allowed":
            return None
        # Mounted Supervisor routes validate combined credentials with their own request guards.
        if decision == "refused" and SESSION_HEADER in headers:
            return None
        session = await _current_mobile_session(scope, token)
        if session is None:
            return None
        if decision == "refused":
            return "read_only_session"
        if (len(headers.getlist(USER_SESSION_HEADER)) > 1 or SESSION_HEADER in headers
                or any(name in headers for name in _OTHER_CREDENTIALS)):
            return "mixed_credentials"
        return None if session.supervisor_control else "supervisor_control_required"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        refusal = await self._refusal(scope) if scope["type"] == "http" else None
        if refusal is not None:
            await JSONResponse({"detail": refusal}, status_code=403)(scope, receive, send)
            return
        await self.app(scope, receive, send)
