"""A terminal ticket of a local session works only on the factory's own computer, like the session (v4.7 SI-A5a)."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime

import pytest
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosedError, InvalidStatus

from app.api.v1 import supervisor_sessions
from app.config import settings
from app.models.database import FactoryUser, MailExternalActor, SupervisorSession, TeamGithubScope
from app.services.agent_bridge import discovery, terminal_access
from app.services.agent_bridge.attachments import agent_bridge_attachment_service
from app.services.cc_bridge.pty_relay import PtyRelay
from tests import auth_clients as callers
from tests.test_auth_clients import TEAM_ID
from tests.test_auth_clients import session_maker as session_maker

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

API = settings.api_v1_prefix
TARGET = "deck:0.0"
HERE, ELSEWHERE = "127.0.0.1", "203.0.113.9"
REFUSED = "local_session_requires_local_request"
PANE = {"tmux_target": TARGET, "pane_id": "%10", "pid": "110"}
# Where to get a ticket, and where to use it. The last one uses it to upload a file.
CONSUMERS = {
    "cc-bridge": (f"/cc-bridge/token?target={TARGET}", f"/cc-bridge/sessions/{TARGET}/terminal"),
    "agent-bridge": (f"/agent-bridge/token?target={TARGET}", f"/agent-bridge/sessions/{TARGET}/terminal"),
    "supervisor": ("/supervisor-sessions/1/terminal-ticket", "/supervisor-sessions/1/terminal"),
    "attachment": (f"/agent-bridge/token?target={TARGET}&purpose=attachment",
                   f"/agent-bridge/sessions/{TARGET}/attachments"),
}


@pytest.fixture
def reached(monkeypatch):
    """What got past the ticket check. No tmux, no pane and no file."""
    reached = []

    async def relay(self, websocket, *, subprotocol=None):
        reached.append("terminal")
        await websocket.accept(subprotocol=subprotocol)
        await websocket.close()

    async def supervisor(self):
        reached.append("terminal")
        await self.socket.close()

    async def store(db, *, target, **_):
        reached.append("attachment")
        return {"id": 1, "target": target, "mime_type": "text/plain", "size_bytes": 1, "sha256": "0",
                "agent_path": "/fixture", "prompt_text": "fixture", "created_at": datetime(2026, 1, 1)}

    monkeypatch.setattr(PtyRelay, "run", relay)
    monkeypatch.setattr(supervisor_sessions._TerminalConnection, "run", supervisor)
    monkeypatch.setattr(agent_bridge_attachment_service, "create_attachment", store)
    monkeypatch.setattr(discovery, "discover_agent_sessions", lambda: [PANE])
    monkeypatch.setattr(terminal_access, "_resolve_legacy_session", lambda target: "deck")
    return reached


@asynccontextmanager
async def signed_in_admin(session_maker, method):  # noqa: F811
    """An admin with a local or a GitHub session, and one running Supervisor."""
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db:
            caller = callers.local_person(app, db, "admin") if method == "local" else callers.admin(app, db)
            async with caller as person:
                actor = MailExternalActor(actor_key="fixture", display_name="Fixture", token_hash="fixture")
                scope = TeamGithubScope(preset_id=TEAM_ID, repo_owner="example", repo_name="test", repo_path="/fixture")
                db.add_all([actor, scope])
                await db.flush()
                db.add(SupervisorSession(
                    id=1, actor_id=actor.id, owner_user_id=await db.scalar(select(FactoryUser.id)), preset_id=TEAM_ID,
                    scope_id=scope.id, provider="codex-cli", state="running", pane_id="%7", pane_pid=4242,
                    pane_proc_start="1234"))
                await db.commit()
                yield app, person


async def get_ticket(person, consumer):
    issued = await person.get(f"{API}{CONSUMERS[consumer][0]}")
    assert issued.status_code == 200, issued.text
    return issued.json()["token"]


def use_ticket(app, person, consumer, token, *, address, headers=None):
    """Use the ticket from ``address``, at the host name that this person uses. Returns the refusal, or None."""
    use = CONSUMERS[consumer][1]
    client = TestClient(app, base_url=str(person.base_url), client=(address, 50000), headers=headers)
    if consumer == "attachment":
        answer = client.post(f"{API}{use}", files={"file": ("a.txt", b"a")},
                             headers={"X-Synth-City-Terminal-Token": token})
        return None if answer.is_success else (answer.status_code, answer.json()["detail"])
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect(f"{API}{use}", subprotocols=[f"deck-terminal.{token}"],
                                      headers={"host": person.base_url.netloc.decode()}) as socket:
            while True:
                socket.receive_json()
    return None if closed.value.code == 1000 else (closed.value.code, closed.value.reason)


@pytest.mark.parametrize("consumer", CONSUMERS)
@pytest.mark.parametrize(("address", "headers"), [
    pytest.param(ELSEWHERE, None, id="another computer"),
    pytest.param(HERE, {"X-Forwarded-For": ELSEWHERE}, id="a proxy on this one"),
])
async def test_local_ticket_is_refused_on_a_remote_socket(session_maker, reached, consumer, address, headers):  # noqa: F811
    async with signed_in_admin(session_maker, "local") as (app, person):
        token = await get_ticket(person, consumer)
        refusal = use_ticket(app, person, consumer, token, address=address, headers=headers)
        assert refusal == (403 if consumer == "attachment" else 4403, REFUSED)
        # The refused ticket is spent.
        assert use_ticket(app, person, consumer, token, address=HERE)[0] == (401 if consumer == "attachment" else 4401)
    assert reached == []


@asynccontextmanager
async def served(app):
    """The app behind the real server, on a free port of this computer. It starts no background work."""
    server = uvicorn.Server(uvicorn.Config(app, host=HERE, port=0, lifespan="off", log_config=None))
    serving = asyncio.create_task(server.serve())
    try:
        while not server.started:
            assert not serving.done()
            await asyncio.sleep(0.01)
        yield f"localhost:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        await serving


@pytest.mark.parametrize("consumer", ["cc-bridge", "agent-bridge", "supervisor"])
async def test_a_real_client_sees_why_its_socket_is_refused(session_maker, reached, consumer):  # noqa: F811
    """A close before the handshake reaches a real client as HTTP 403, without the code. A browser also drops a
    handshake that does not return its protocol."""
    async with signed_in_admin(session_maker, "local") as (app, person), served(app) as host:
        protocol = f"deck-terminal.{await get_ticket(person, consumer)}"
        async with connect(f"ws://{host}{API}{CONSUMERS[consumer][1]}", subprotocols=[protocol], proxy=None,
                           additional_headers={"X-Forwarded-For": ELSEWHERE}) as socket:
            returned = socket.subprotocol == protocol
            assert returned   # without the ticket in the output
            with pytest.raises(ConnectionClosedError) as closed:
                while True:
                    await socket.recv()
    assert (closed.value.rcvd.code, closed.value.rcvd.reason) == (4403, REFUSED)
    assert reached == []


# The older refusals (#2872): an unusable ticket on a bridge, and on the Supervisor terminal ended access or a page of
# another origin.
REFUSALS = [
    pytest.param(consumer, f"mode={mode}", None, 4401, "Invalid or expired token", id=f"{consumer}-{mode}")
    for consumer in ("cc-bridge", "agent-bridge") for mode in ("readonly", "interactive")
] + [
    pytest.param("supervisor", f"purpose={purpose}", origin, code, reason, id=f"supervisor-{purpose}-{reason}")
    for purpose in ("watch", "type")
    for origin, code, reason in ((None, 4401, "access_ended"), ("https://unrelated.invalid", 4403, "invalid_origin"))
]
# The switch off with GitHub sign-in set up, as in v4.6. Without it there is no Supervisor terminal to refuse.
V46_SIGNIN = {"signin_required": False, "github_oauth_client_id": "fixture", "github_oauth_client_secret": "fixture",
              "operator_token": "fixture-key", "synth_city_public_url": "http://localhost:8000",
              "mail_capability_tokens_required": True}


@pytest.mark.parametrize(("consumer", "query", "origin", "code", "reason"), REFUSALS)
@pytest.mark.parametrize("required", [True, False], ids=["sign-in required", "switch off"])
async def test_a_real_client_reads_an_older_refusal_under_required_sign_in(
    session_maker, reached, monkeypatch, required, consumer, query, origin, code, reason,  # noqa: F811
):
    """With the switch off, each client gets exactly what it got before."""
    async with signed_in_admin(session_maker, "github") as (app, person), served(app) as host:
        # A page of another origin is refused before its ticket is looked at, so a good one stays good.
        ticket = await get_ticket(person, consumer) if origin else "not-a-ticket"
        protocol = f"deck-terminal.{ticket}"
        for name, value in ({} if required else V46_SIGNIN).items():
            monkeypatch.setattr(settings, name, value)
        client = connect(f"ws://{host}{API}{CONSUMERS[consumer][1]}?{query}", subprotocols=[protocol], proxy=None,
                         origin=origin)
        if not required and consumer != "supervisor":
            with pytest.raises(InvalidStatus) as rejected:
                async with client:
                    pass
            assert rejected.value.response.status_code == 403
        else:
            async with client as socket:
                returned = socket.subprotocol == protocol
                assert returned if required else socket.subprotocol is None
                if consumer == "supervisor":
                    assert json.loads(await socket.recv()) == {"type": "closed", "code": code, "reason": reason}
                with pytest.raises(ConnectionClosedError) as closed:
                    await socket.recv()
            assert (closed.value.rcvd.code, closed.value.rcvd.reason) == (code, reason)
        assert reached == []
        if origin:
            monkeypatch.setattr(settings, "signin_required", True)
            assert use_ticket(app, person, consumer, ticket, address=HERE) is None


@pytest.mark.parametrize("consumer", CONSUMERS)
async def test_local_ticket_works_on_a_local_socket(session_maker, reached, consumer):  # noqa: F811
    async with signed_in_admin(session_maker, "local") as (app, person):
        assert use_ticket(app, person, consumer, await get_ticket(person, consumer), address=HERE) is None
    assert len(reached) == 1


@pytest.mark.parametrize("consumer", CONSUMERS)
async def test_github_ticket_is_unchanged(session_maker, reached, consumer):  # noqa: F811
    async with signed_in_admin(session_maker, "github") as (app, person):
        assert use_ticket(app, person, consumer, await get_ticket(person, consumer), address=ELSEWHERE) is None
    assert len(reached) == 1
