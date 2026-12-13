"""Apply mobile HTTP restrictions before request validation and route authority."""

from starlette._utils import get_route_path
from starlette.datastructures import Headers, QueryParams
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app import database
from app.services.user_sessions import USER_SESSION_HEADER, resolve_mobile_session_identity, signin_enabled

MOBILE_WRITE_EXEMPTIONS = frozenset({("POST", "/auth/sign-out")})
_READ_METHODS = frozenset({"GET", "HEAD"})
_TICKET_PATHS = frozenset({"/agent-bridge/token", "/cc-bridge/token"})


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
        return relative in _TICKET_PATHS and QueryParams(scope["query_string"]).get("purpose", "readonly") != "readonly"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and signin_enabled():
            token = Headers(scope=scope).get(USER_SESSION_HEADER)
            if token and self._restricted(scope):
                async with database.AsyncSessionLocal() as db:
                    mobile = await resolve_mobile_session_identity(db, token)
                if mobile is not None:
                    response = JSONResponse({"detail": "read_only_session"}, status_code=403)
                    await response(scope, receive, send)
                    return
        await self.app(scope, receive, send)
