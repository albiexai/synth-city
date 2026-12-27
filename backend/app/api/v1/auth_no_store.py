"""No cache may keep an answer of the sign-in routes."""

from starlette._utils import get_route_path
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class AuthNoStore:
    """Mark every answer under ``/auth``, also a refusal that comes before the route. Nothing else changes."""

    def __init__(self, app: ASGIApp, api_prefix: str):
        self.app = app
        self.prefix = f"{api_prefix}/auth/"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not get_route_path(scope).startswith(self.prefix):
            await self.app(scope, receive, send)
            return

        async def send_no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_no_store)
