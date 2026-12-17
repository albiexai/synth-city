"""Apply mobile HTTP restrictions before request validation and route authority."""

import re
from contextlib import asynccontextmanager, nullcontext

from starlette._utils import get_route_path
from starlette.datastructures import Headers, QueryParams
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app import database
from app.services.supervisor_caller import SESSION_HEADER
from app.services.user_sessions import USER_SESSION_HEADER, resolve_mobile_session_identity, signin_enabled

MOBILE_WRITE_EXEMPTIONS = frozenset({("POST", "/auth/sign-out")})
_READ_METHODS = frozenset({"GET", "HEAD"})
_TICKET_PATHS = frozenset({"/agent-bridge/token", "/cc-bridge/token"})
_SUPERVISOR_TICKET = re.compile(r"/supervisor-sessions/[^/]+/terminal-ticket")


async def _has_current_mobile_session(scope: Scope, token: str) -> bool:
    overrides = getattr(scope.get("app"), "dependency_overrides", {})
    provider = overrides.get(database.get_db)
    connection = database.AsyncSessionLocal() if provider is None else asynccontextmanager(provider)()
    async with connection as db:
        # A mounted dependency may lend a session with an existing transaction.
        transaction = nullcontext() if db.in_transaction() else db.begin()
        with db.no_autoflush:
            async with transaction:
                return await resolve_mobile_session_identity(db, token) is not None


class MobileSessionAuthority:
    def __init__(self, app: ASGIApp, api_prefix: str):
        self.app = app
        self.api_prefix = api_prefix

    def _restricted(self, scope: Scope) -> bool:
        path = get_route_path(scope)
        relative = path.removeprefix(self.api_prefix) if path.startswith(f"{self.api_prefix}/") else None
        method = scope["method"]
        if method not in _READ_METHODS:
            return (method, relative) not in MOBILE_WRITE_EXEMPTIONS
        purpose = QueryParams(scope["query_string"]).get("purpose")
        if relative is not None and _SUPERVISOR_TICKET.fullmatch(relative):
            return purpose not in (None, "watch")
        return relative in _TICKET_PATHS and purpose not in (None, "readonly")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and signin_enabled():
            headers = Headers(scope=scope)
            token = headers.get(USER_SESSION_HEADER)
            # Mounted Supervisor routes validate combined credentials with their own request guards.
            if (token and SESSION_HEADER not in headers and self._restricted(scope)
                    and await _has_current_mobile_session(scope, token)):
                response = JSONResponse({"detail": "read_only_session"}, status_code=403)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
