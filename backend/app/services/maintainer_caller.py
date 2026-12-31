"""The maintainer's token has a header of its own, and it opens only the routes listed here."""

from fastapi import HTTPException, Request, WebSocketException
from starlette.requests import HTTPConnection

MAINTAINER_TOKEN_HEADER = "X-Synth-City-Maintainer-Token"
# (method, path with its prefix). Empty until the message routes arrive (#3229).
MAINTAINER_ROUTES: frozenset[tuple[str, str]] = frozenset()


def maintainer_header_gate(connection: HTTPConnection) -> None:
    """Refuse this header on every other route, also on a public one and beside a credential that would pass."""
    from app.services.supervisor_caller import supervisor_route_key

    if MAINTAINER_TOKEN_HEADER not in connection.headers:
        return
    if not isinstance(connection, Request):
        raise WebSocketException(1008, reason="maintainer_route_not_allowed")
    if supervisor_route_key(connection) not in MAINTAINER_ROUTES:
        raise HTTPException(403, detail="maintainer_route_not_allowed")
