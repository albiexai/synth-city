"""A bounded HTTPS sign sent only after the enabled controller rounds actually turn."""
import asyncio
import json
import re
import socket
import ssl
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from ipaddress import ip_address, ip_network, IPv4Address, IPv6Address
from time import monotonic
from urllib.parse import SplitResult, urlsplit

import certifi
import h11

CALL_SECONDS = 10
RESPONSE_BYTES = 32 * 1024
SIGN_SECONDS = 300
_AUTHORITY = re.compile(r"(?:\[[a-fA-F0-9:.]+\]|[a-zA-Z0-9.-]+)(?::[0-9]+)?")
_METADATA = {ip_address(address) for address in ("100.100.100.200", "168.63.129.16", "fd00:ec2::254", "fd20:ce::254")}
IPAddress = IPv4Address | IPv6Address
_TRANSLATION = (ip_network("64:ff9b::/96"), ip_network("64:ff9b:1::/48"))


def parse_url(value: object) -> SplitResult:
    """Reject ambiguous targets before DNS. The exception contains only a fixed message."""
    try:
        if (not isinstance(value, str) or not 1 <= len(value) <= 4096
                or any(not 33 <= ord(char) <= 126 for char in value) or "#" in value or "\\" in value):
            raise ValueError
        url = urlsplit(value)
        if (url.scheme != "https" or not _AUTHORITY.fullmatch(url.netloc)
                or not url.hostname or url.port == 0):
            raise ValueError
        return url
    except ValueError:
        raise ValueError("invalid sign of life address") from None


def _normalized(address: IPAddress) -> IPAddress:
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _refused(address: IPAddress, local: set[IPAddress]) -> bool:
    address = _normalized(address)
    if (address in local or address in _METADATA or address.is_loopback or address.is_link_local
            or address.is_unspecified or address.is_multicast or address.is_reserved):
        return True
    # Block transition ranges rather than letting an embedded IPv4 target evade its checks.
    return isinstance(address, IPv6Address) and (
        address.sixtofour is not None or address.teredo is not None or any(address in net for net in _TRANSLATION))


async def _resolve(host: str, port: int) -> list[IPAddress]:
    # The system resolver is used exactly once. It may keep working after cancellation, but cannot open a connection.
    answers = await asyncio.to_thread(socket.getaddrinfo, host, port, 0, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    return [ip_address(row[4][0]) for row in answers]


async def _local_addresses() -> set[IPAddress]:
    # All local interface addresses, including aliases and IPv6. Unknown interface state fails closed.
    process = await asyncio.create_subprocess_exec("ip", "-j", "address", "show",
                                                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        output, _ = await process.communicate()
        if process.returncode:
            raise OSError
        addresses = {_normalized(ip_address(entry["local"])) for interface in json.loads(output)
                     for entry in interface["addr_info"]}
        if not addresses:
            raise OSError
        return addresses
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()


def _tls_context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=certifi.where())
    return context


async def _exchange(url: SplitResult, address: IPAddress, port: int,
                    can_send: Callable[[], bool] | None) -> bool:
    # No HTTP client, proxy, redirect machinery, or URL logging. Numeric-only connect; TLS still verifies the name.
    context = await asyncio.to_thread(_tls_context)
    reader, writer = await asyncio.open_connection(
        host=str(address), port=port, family=socket.AF_INET if address.version == 4 else socket.AF_INET6,
        flags=socket.AI_NUMERICHOST, ssl=context, server_hostname=url.hostname, limit=RESPONSE_BYTES)
    try:
        if can_send is not None and not can_send():
            return False
        path = (url.path or "/") + ("?" + url.query if url.query else "")
        http = h11.Connection(h11.CLIENT, max_incomplete_event_size=RESPONSE_BYTES)
        writer.write(http.send(h11.Request(method="GET", target=path,
                                           headers=[("Host", url.netloc), ("Connection", "close"),
                                                    ("Accept-Encoding", "identity")]))
                     + http.send(h11.EndOfMessage()))
        await writer.drain()
        received = 0
        while True:
            event = http.next_event()
            if isinstance(event, h11.Response) and not 200 <= event.status_code < 300:
                return False
            if isinstance(event, h11.EndOfMessage):
                return True
            if event is h11.PAUSED or isinstance(event, h11.ConnectionClosed):
                return False
            if event is h11.NEED_DATA:
                chunk = await reader.read(min(4096, RESPONSE_BYTES + 1 - received))
                received += len(chunk)
                if received > RESPONSE_BYTES:
                    return False
                http.receive_data(chunk)
    finally:
        writer.transport.abort()


async def call(value: object, can_send: Callable[[], bool] | None = None) -> bool:
    """The periodic sign and the admin test share this path, and receive only a fixed boolean."""
    if value is None:
        return False
    try:
        async with asyncio.timeout(CALL_SECONDS):
            url = parse_url(value)
            port = url.port or 443
            assert url.hostname is not None  # parse_url checked it
            answers = await _resolve(url.hostname, port)
            local = await _local_addresses()
            if not answers or any(_refused(address, local) for address in answers):
                return False
            if can_send is not None and not can_send():
                return False
            return await _exchange(url, _normalized(answers[0]), port, can_send)
    except Exception:  # Every network/parser error may contain a secret. Do not retain, log or return it.
        return False


class LoopProgress:
    """Only real completed controller rounds renew evidence of liveness."""

    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self._clock = clock
        self._limits: dict[str, float] = {}
        self._completed: dict[str, float] = {}

    def configure(self, limits: dict[str, float]) -> None:
        self._limits = limits.copy()
        self._completed.clear()

    def expect_optional(self, name: str, limit: float) -> None:
        # Only the production lifespan enables monitoring; optional loops register when started.
        if self._limits:
            self._limits[name] = limit
            self._completed.pop(name, None)

    def completed(self, name: str) -> None:
        if name in self._limits:
            self._completed[name] = self._clock()

    def ready(self) -> bool:
        now = self._clock()
        return bool(self._limits) and all(
            name in self._completed and now - self._completed[name] <= limit
            for name, limit in self._limits.items())


progress = LoopProgress()
# The last periodic sign that got through, with its address. Only in memory: the address is a secret.
_sent: tuple[str, datetime] | None = None


def forget_sent() -> None:
    """The address changed: a sign to the old one says nothing about the new one."""
    global _sent
    _sent = None


def state(value: str | None) -> dict:
    """For the admin report: if an address is set, and when a sign last got through to it. Never the address."""
    return {"set": value is not None, "sent_at": _sent[1] if _sent and _sent[0] == value else None}


async def send_if_alive(get_url: Callable[[], str | None], observed: LoopProgress,
                        dispatch_ready: Callable[[], bool]) -> bool:
    def alive() -> bool:
        return observed.ready() and dispatch_ready()

    global _sent
    if not alive():
        return False
    value = get_url()
    sent = await call(value, can_send=lambda: alive() and get_url() == value)
    if sent and get_url() == value:
        _sent = (value, datetime.now(timezone.utc))
    return sent


async def run(get_url: Callable[[], str | None], observed: LoopProgress,
              dispatch_ready: Callable[[], bool], clock: Callable[[], float] = monotonic,
              first_after: float = SIGN_SECONDS) -> None:
    due = clock() + first_after
    while True:
        await asyncio.sleep(max(0, due - clock()))
        await send_if_alive(get_url, observed, dispatch_ready)
        # Keep the cadence, and do not send a burst after a suspended controller resumes.
        due += SIGN_SECONDS
        while due <= clock():
            due += SIGN_SECONDS


@asynccontextmanager
async def running(get_url: Callable[[], str | None], dispatch_ready: Callable[[], bool]):
    task = None
    def begin():
        nonlocal task
        task = asyncio.create_task(run(get_url, progress, dispatch_ready, first_after=0), name="host-sign-of-life")
    timer = asyncio.get_running_loop().call_later(SIGN_SECONDS, begin)
    try:
        yield
    finally:
        timer.cancel()
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        progress.configure({})
