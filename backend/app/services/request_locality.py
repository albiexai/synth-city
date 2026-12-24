"""Does a request come from a browser on the factory's own computer? Local sessions rest on this rule (v4.7 SI-A3)."""
from __future__ import annotations

import re
from ipaddress import ip_address

from starlette.requests import HTTPConnection

# Anything else in these headers is not local, also when a browser would accept it.
_AUTHORITY = re.compile(r"(localhost|[0-9.]+|\[[0-9a-f.]*:[0-9a-f:.]+\])(?::[0-9]{1,5})?", re.ASCII | re.IGNORECASE)
_ORIGIN = re.compile(r"https?://([^/?#\\]+)", re.IGNORECASE)
_REFERER = re.compile(r"https?://([^/?#\\]+)(?:[/?#].*)?", re.IGNORECASE)
# Vite adds the last one when the browser is on another computer (SI-A13a).
_PROXY_HEADERS = frozenset({
    "forwarded", "via", "x-real-ip", "cf-connecting-ip", "true-client-ip", "x-synth-city-remote-peer",
})


def _is_loopback(address: str) -> bool:
    try:
        ip = ip_address(address)
    except ValueError:
        return False
    return (getattr(ip, "ipv4_mapped", None) or ip).is_loopback


def _is_local_authority(authority: str) -> bool:
    """``localhost`` or a loopback address, with any port: a tunnel and Vite both change the port."""
    match = _AUTHORITY.fullmatch(authority)
    return match is not None and (match[1].lower() == "localhost" or _is_loopback(match[1].strip("[]")))


def _is_local_page(values: list[str], form: re.Pattern[str]) -> bool:
    """The header is absent, or it occurs once and names a page on this computer."""
    if not values:
        return True
    match = form.fullmatch(values[0])
    return len(values) == 1 and match is not None and _is_local_authority(match[1])


def is_local_request(connection: HTTPConnection) -> bool:
    """True only without any sign of another computer, another site or a proxy. It also takes a WebSocket."""
    headers = connection.headers
    if connection.client is None or not _is_loopback(connection.client.host):
        return False
    hosts = headers.getlist("host")
    if len(hosts) != 1 or not _is_local_authority(hosts[0]):
        return False
    if not _is_local_page(headers.getlist("origin"), _ORIGIN):
        return False
    if not _is_local_page(headers.getlist("referer"), _REFERER):
        return False
    if any("cross-site" in value.lower() for value in headers.getlist("sec-fetch-site")):
        return False
    # uvicorn replaces the client address with X-Forwarded-For when a proxy on this computer sends it.
    return not any(name in _PROXY_HEADERS or name.startswith("x-forwarded-") for name in headers.keys())
