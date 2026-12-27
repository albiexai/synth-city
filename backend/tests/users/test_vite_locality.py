"""The product's Vite proxy in front of the real controller: a browser on another computer is not local (v4.7 SI-A13a).

These tests need ``frontend/node_modules``, which the hosted backend job does not have. There,
``frontend/tests/vite-proxy.test.ts`` runs the same proxy in front of a stand-in controller.
"""

import asyncio
import json
import shutil
import socket
from asyncio.subprocess import DEVNULL, PIPE
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from app.config import settings
from app.main import app as real_app
from tests.auth_clients import emergency_key
from tests.test_auth_clients import session_maker as session_maker
from tests.test_local_terminal_tickets import CONSUMERS, HERE, REFUSED, get_ticket, served, signed_in_admin
from tests.test_local_terminal_tickets import reached as reached
from tests.users import test_switch_off_is_v461 as v461

FRONTEND = Path(__file__).resolve().parents[3] / "frontend"
VITE, NODE = FRONTEND / "node_modules/vite/dist/node/index.js", shutil.which("node")
pytestmark = [
    pytest.mark.asyncio, pytest.mark.invariant,
    pytest.mark.skipif(NODE is None or not VITE.exists(), reason="needs node and frontend/node_modules"),
]
MARK = b"x-synth-city-remote-peer"
# The product's config on a free port. Only the addresses change. It ends when its standard input closes.
START_VITE = """
const [vite, configFile, host, target] = process.argv.slice(1)
const { createServer, loadConfigFromFile } = await import(vite)
const environment = { command: 'serve', mode: 'development' }
const { config } = await loadConfigFromFile(environment, configFile, undefined, 'silent', undefined, 'runner')
config.server.proxy['/api'].target = target
const server = await createServer({
  ...config, configFile: false, logLevel: 'silent', optimizeDeps: { noDiscovery: true },
  server: { ...config.server, host, port: 0, watch: null },
})
await server.listen()
console.log(JSON.stringify(server.httpServer.address()))
process.stdin.resume().on('end', () => process.exit())
"""
# A network request of the test itself. v461 forbids those of the product by replacing the method.
_send = httpx.AsyncHTTPTransport.handle_async_request


def _own_address():
    """An address of this computer that is not loopback. It stands in for another computer. Nothing is sent."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
        except OSError:
            return None
        address = probe.getsockname()[0]
    return None if address.startswith(("127.", "0.")) else address


ELSEWHERE = _own_address()
elsewhere = pytest.param(ELSEWHERE, id="another address", marks=pytest.mark.skipif(
    ELSEWHERE is None, reason="this computer has only loopback addresses"))
here = pytest.param(HERE, id="this computer")


class Vite:
    def __init__(self, address, port, controller):
        self.address, self.port, self.controller = address, port, controller
        self.marks = []  # for each request that reached the controller, the values of the mark


@asynccontextmanager
async def behind_vite(app, address, tmp_path):
    """Serve the app on loopback, and Vite in front of it on ``address``."""
    async def recorded(scope, receive, send):
        vite.marks.append([value for name, value in scope["headers"] if name == MARK])
        await app(scope, receive, send)

    async with served(recorded) as controller:
        process = await asyncio.create_subprocess_exec(
            NODE, "--input-type=module", "-e", START_VITE, str(VITE), str(FRONTEND / "vite.config.ts"), address,
            f"http://{controller}", cwd=FRONTEND, env={"HOME": str(tmp_path)}, stdin=PIPE, stdout=PIPE, stderr=DEVNULL)
        try:
            listening = json.loads(await asyncio.wait_for(process.stdout.readline(), 30))
            vite = Vite(listening["address"], listening["port"], controller)
            assert vite.address == address
            yield vite
        finally:
            process.stdin.close()
            await asyncio.wait_for(process.wait(), 10)


@pytest.mark.parametrize("address", [here, elsewhere])
async def test_local_session_works_only_from_this_computer(address, session_maker, tmp_path):  # noqa: F811
    async with signed_in_admin(session_maker, "local") as (app, person), behind_vite(app, address, tmp_path) as vite:
        page = f"localhost:{vite.port}"
        headers = {**person.headers, "Host": page, "Origin": f"http://{page}"}
        async with httpx.AsyncClient(base_url=f"http://{address}:{vite.port}", headers=headers) as browser:
            for added in ({}, {"Expect": "100-continue"}, {MARK.decode(): ""}):
                answer = await browser.get(f"{settings.api_v1_prefix}/auth/me", headers=added)
                if address == HERE:
                    assert (answer.status_code, answer.json()["credential"]) == (200, "session")
                else:
                    assert (answer.status_code, answer.json()) == (401, {"detail": REFUSED})
    assert vite.marks == [[] if address == HERE else [b"1"]] * 3


@pytest.mark.parametrize("added", [{}, {"Expect": "100-continue"}], ids=["a browser's request", "with Expect"])
@pytest.mark.parametrize("address", [here, elsewhere])
async def test_local_terminal_works_only_from_this_computer(address, added, session_maker, reached, tmp_path):  # noqa: F811
    async with signed_in_admin(session_maker, "local") as (app, person), behind_vite(app, address, tmp_path) as vite:
        protocol = f"deck-terminal.{await get_ticket(person, 'agent-bridge')}"
        page = f"localhost:{vite.port}"
        async with connect(
            f"ws://{page}{settings.api_v1_prefix}{CONSUMERS['agent-bridge'][1]}", host=address, port=vite.port,
            origin=f"http://{page}", subprotocols=[protocol], proxy=None, additional_headers=added,
        ) as terminal:
            with pytest.raises(ConnectionClosed) as closed:
                while True:
                    await terminal.recv()
    end = (closed.value.rcvd.code, closed.value.rcvd.reason)
    if address == HERE:
        assert (end[0], reached, vite.marks) == (1000, ["terminal"], [[]])
    else:
        assert (end, reached, vite.marks) == ((4403, REFUSED), [], [[b"1"]])


@pytest.mark.parametrize("address", [elsewhere])
async def test_a_github_session_and_the_key_work_from_another_computer(address, session_maker, tmp_path):  # noqa: F811
    """With sign-in required, the mark refuses a local session only."""
    async with signed_in_admin(session_maker, "github") as (app, person), emergency_key(app) as key, \
            behind_vite(app, address, tmp_path) as vite:
        for headers, credential in ((person.headers, "session"), (key.headers, "emergency_key")):
            async with httpx.AsyncClient(base_url=f"http://{address}:{vite.port}", headers=headers) as browser:
                answer = await browser.get(f"{settings.api_v1_prefix}/auth/me")
            assert (answer.status_code, answer.json()["role"], answer.json()["credential"]) == (200, "admin", credential)
    assert vite.marks == [[b"1"]] * 2


@pytest.mark.parametrize("address", [elsewhere])
async def test_the_mark_changes_no_answer_with_the_switch_off(address, monkeypatch, tmp_path):
    class ThroughVite(httpx.AsyncHTTPTransport):
        async def handle_async_request(self, request):
            host, port = address, vite.port
            if not request.url.path.startswith("/api/"):  # Vite forwards only these; /health goes straight.
                host, port = HERE, int(vite.controller.rpartition(":")[2])
            request.url = request.url.copy_with(host=host, port=port)  # The Host header stays localhost.
            return await _send(self, request)

    async with behind_vite(real_app, address, tmp_path) as vite:
        answers = await v461._ask_everything(monkeypatch, tmp_path, 5, ThroughVite())
    columns, recorded = v461._load(5)
    assert v461._differences(recorded, v461._without_new_columns(answers, columns), 5) == []
    straight = [request for request in v461.REQUESTS if request[2] == "health"]
    assert vite.marks == [[]] * len(straight) + [[b"1"]] * (len(v461.REQUESTS) - len(straight))
