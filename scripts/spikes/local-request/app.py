"""Spike #2626 (SI-SP1): what does the controller see of a local request?

A bare ASGI app that stands in for the controller. It reports the client address,
a few headers and the verdict of a draft locality rule. It never reads cookies,
credentials or bodies, and it imports nothing from the product. See README.md.
"""

import ipaddress
import json
import re
from urllib.parse import urlsplit

PAGE_HEADERS = ("host", "origin", "referer", "sec-fetch-site")
FORWARDING_HEADERS = (
    "forwarded",
    "via",
    "x-real-ip",
    "cf-connecting-ip",
    "true-client-ip",
    "x-synth-city-remote-peer",
)
HOST = re.compile(r"(\[[^\[\]]*\]|[^\[\]:]*)(:\d{1,5})?")


def _values(scope, name):
    return [v.decode("latin-1") for k, v in scope["headers"] if k == name.encode()]


def _is_loopback(address):
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return (getattr(ip, "ipv4_mapped", None) or ip).is_loopback


def _is_local_host(value):
    match = HOST.fullmatch(value)
    if not match:
        return False
    name = match[1].strip("[]")
    return name.lower() == "localhost" or _is_loopback(name)


def _is_local_page(value):
    try:
        url = urlsplit(value)
    except ValueError:
        return False
    return url.scheme in ("http", "https") and _is_local_host(url.netloc)


def client_is_loopback(scope):
    client = scope.get("client")
    return bool(client) and _is_loopback(client[0])


def one_local_host(scope):
    hosts = _values(scope, "host")
    return len(hosts) == 1 and _is_local_host(hosts[0])


def page_is_local(scope):
    for name in ("origin", "referer"):
        values = _values(scope, name)
        if len(values) > 1 or not all(map(_is_local_page, values)):
            return False
    return "cross-site" not in _values(scope, "sec-fetch-site")


def forwarding_headers(scope):
    names = (k.decode("latin-1") for k, _ in scope["headers"])
    return [n for n in names if n in FORWARDING_HEADERS or n.startswith("x-forwarded-")]


def no_forwarding_header(scope):
    return not forwarding_headers(scope)


# The draft of A3's four clauses. All must hold.
CLAUSES = (client_is_loopback, one_local_host, page_is_local, no_forwarding_header)


def failed_clauses(scope):
    return [clause.__name__ for clause in CLAUSES if not clause(scope)]


def is_local_request(scope):
    return not failed_clauses(scope)


def report(scope):
    failed = failed_clauses(scope)
    return {
        "request": f"{scope.get('method', 'WEBSOCKET')} {scope['path']}",
        "client": list(scope.get("client") or []),
        **{name: _values(scope, name) for name in PAGE_HEADERS},
        "forwarding": {n: _values(scope, n) for n in forwarding_headers(scope)},
        "verdict": "not local" if failed else "local",
        "failed": failed,
    }


# Open /api/spike in a browser: it sends a GET, a POST and a WebSocket and shows
# what arrived. The path is under /api because Vite proxies only that.
PAGE = b"""<!doctype html><meta charset="utf-8"><title>local request spike</title>
<pre id="out"></pre>
<script>
const out = document.getElementById('out')
const show = (line) => { out.textContent += line + '\\n' }
async function run() {
  for (const method of ['GET', 'POST']) {
    show(await (await fetch('/api/spike/' + method.toLowerCase(), { method })).text())
  }
  const socket = new WebSocket(location.origin.replace(/^http/, 'ws') + '/api/spike/ws')
  socket.onmessage = (event) => { show(event.data); show('done') }
  socket.onerror = () => show('WebSocket failed')
}
run().catch((error) => show('failed: ' + error))
</script>
"""


async def app(scope, receive, send):
    if scope["type"] not in ("http", "websocket"):
        return
    seen = json.dumps(report(scope))
    print(seen, flush=True)
    if scope["type"] == "websocket":
        await receive()
        await send({"type": "websocket.accept"})
        await send({"type": "websocket.send", "text": seen})
        await send({"type": "websocket.close"})
        return
    page = scope["path"] == "/api/spike"
    content_type = b"text/html; charset=utf-8" if page else b"application/json"
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", content_type), (b"cache-control", b"no-store")],
        }
    )
    await send({"type": "http.response.body", "body": PAGE if page else seen.encode()})
