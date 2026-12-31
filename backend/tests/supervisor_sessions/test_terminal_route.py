"""S5c terminal routes using an isolated database and an inert pane hub."""

import asyncio
from datetime import datetime, timedelta
from threading import Event
import time

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
import pytest
import pytest_asyncio
from sqlalchemy import select
from starlette.websockets import WebSocket, WebSocketDisconnect

from app.api.v1 import supervisor_sessions as routes
from app.api.v1.mobile_session_authority import MobileSessionAuthority
from app.api.v1.read_authority import require_read_authority
from app.api.v1.router import router
from app.models.database import FactoryAuditEvent, SupervisorSession, SupervisorWriterReservation, UserSession
from app.services import factory_audit_service as audit
from app.services.bridge_terminal_tokens import TERMINAL_PROTOCOL_PREFIX, TerminalTokenStore
from app.services.principal import Principal
from app.services.supervisor_caller import supervisor_header_gate
from app.services.supervisor_sessions import pane_hub, writer
from app.services.team_directors_service import remove_director
from app.services.user_sessions import USER_SESSION_HEADER, create_session
from tests.supervisor_sessions.test_terminal_authority import ADMIN, BOTH, ONE, OWNER, env, signin_config
from tests.users.test_mobile_sessions import mobile_config

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant, pytest.mark.usefixtures("signin_config")]
PATH = "/api/v1/supervisor-sessions"


class FixtureHub:
    def __init__(self):
        self.watchers = {}
        self.writes = []
        self.subscriptions = 0
        self.knows_sizes = []
        self.resizes = []
        self.old_viewers = False
        self.takeovers = 0

    async def subscribe(self, connection_id, *, knows_sizes):
        self.subscriptions += 1
        self.knows_sizes.append(knows_sizes)
        subscriber = self.watchers[connection_id] = pane_hub.Subscriber(asyncio.get_running_loop().time)
        subscriber.offer(b"fixture snapshot")
        return subscriber

    async def unsubscribe(self, connection_id):
        self.watchers.pop(connection_id)

    async def write(self, reservation, items, *, still_typing):
        assert still_typing()
        self.still_typing = still_typing
        self.writes.extend(items)
        self.watchers[reservation.holder_ref].offer({"type": "fixture_written"})

    async def resize(self, reservation, cols, rows, *, end_old_viewers, authorize, still_typing):
        assert await authorize() and still_typing()
        self.still_typing = still_typing
        self.resizes.append((cols, rows, end_old_viewers))
        self.old_viewers = self.old_viewers and not end_old_viewers
        self.watchers[reservation.holder_ref].offer({"type": "fixture_resized", "done": not self.old_viewers})
        return not self.old_viewers

    async def paste_text(self, reservation, text, *, submit, authorize, still_typing):
        assert await authorize() and (still_typing is None or still_typing())
        self.still_typing = still_typing
        self.writes.append(("text", text))
        if submit:
            self.writes.append(("key", "Enter"))


@pytest_asyncio.fixture
async def terminal_client(env, mobile_config, monkeypatch):
    hub = FixtureHub()
    monkeypatch.setattr(pane_hub, "get_pane_hub", lambda _: hub)
    monkeypatch.setattr(routes, "_terminal_tickets", TerminalTokenStore(digest_keys=True))
    app = FastAPI(dependencies=[Depends(supervisor_header_gate), Depends(require_read_authority)])
    app.add_middleware(MobileSessionAuthority, api_prefix="/api/v1")
    app.include_router(router, prefix="/api/v1")
    with TestClient(app) as client:
        yield client, hub


def headers(env, user=OWNER):
    return {USER_SESSION_HEADER: env.tokens[user]}


def issue(client, identity, purpose="watch"):
    response = client.get(f"{PATH}/1/terminal-ticket", params={"purpose": purpose}, headers=identity)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()["token"]


def connect(client, token, purpose="watch", session_id=1, extra="&sizes=1", **kwargs):
    return client.websocket_connect(f"{PATH}/{session_id}/terminal?purpose={purpose}{extra}",
                                    subprotocols=[f"{TERMINAL_PROTOCOL_PREFIX}{token}"], **kwargs)


def mode(socket, read_only):
    socket.send_json({"type": "mode", "readOnly": read_only})
    return socket.receive_json()


def assert_closed(socket, code, reason):
    assert socket.receive_json() == {"type": "closed", "code": code, "reason": reason}
    with pytest.raises(WebSocketDisconnect) as error:
        socket.receive_json()
    assert (error.value.code, error.value.reason) == (code, reason)


async def current_writers(env):
    async with env.sessions() as db:
        return list((await db.scalars(select(SupervisorWriterReservation).where(
            SupervisorWriterReservation.released_at.is_(None),
        ))).all())


@pytest.mark.parametrize(("close_code", "reason"), [
    (1000, "detach"),
    (1001, "detach"),
    (1005, "detach"),
    (1006, "disconnect"),
    (1012, "disconnect"),
])
async def test_owner_types_only_in_writer_mode_and_disconnect_releases(env, terminal_client, close_code, reason):
    client, hub = terminal_client
    token = issue(client, headers(env), "type")
    assert token not in routes._terminal_tickets._tokens
    with connect(client, token, "type") as socket:
        assert socket.receive_bytes() == b"fixture snapshot"
        socket.send_bytes(b"fixture discarded")
        assert mode(socket, False) == {"type": "mode", "readOnly": False}
        assert hub.writes == []
        socket.send_json({"type": "resize", "rows": 24, "cols": 80})
        assert socket.receive_json() == {"type": "fixture_resized", "done": True}
        assert hub.resizes == [(80, 24, False)]
        socket.send_bytes(b"fixture input")
        assert socket.receive_json() == {"type": "fixture_written"}
        assert hub.writes == [("text", "fixture input")]
        assert mode(socket, True) == {"type": "mode", "readOnly": True}
        assert await current_writers(env) == []
        assert mode(socket, False) == {"type": "mode", "readOnly": False}
        socket.close(code=close_code)
    assert await current_writers(env) == []
    assert hub.watchers == {}
    async with env.sessions() as db:
        detached = await db.scalar(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "supervisor_terminal.detach",
        ))
        assert detached is not None and detached.sanitized_reason == reason


async def test_watch_ticket_cannot_enter_writer_mode(env, terminal_client):
    client, hub = terminal_client
    with connect(client, issue(client, headers(env))) as socket:
        assert socket.receive_bytes() == b"fixture snapshot"
        assert mode(socket, False) == {"type": "mode", "readOnly": True}
        socket.send_bytes(b"fixture discarded")
        assert mode(socket, True) == {"type": "mode", "readOnly": True}
    assert hub.writes == [] and await current_writers(env) == []


@pytest.mark.parametrize("message", [{"bytes": b"fixture discarded"}, {"text": '{"type":"resize","cols":120,"rows":40}'}])
async def test_input_rechecks_an_expired_writer_before_forwarding(env, terminal_client, message):
    client, hub = terminal_client
    with connect(client, issue(client, headers(env), "type"), "type") as socket:
        socket.receive_bytes()
        assert mode(socket, False) == {"type": "mode", "readOnly": False}
        async with env.sessions() as db:
            row = (await db.scalars(select(SupervisorWriterReservation))).one()
            row.heartbeat_at = datetime.utcnow() - timedelta(seconds=writer.WRITER_TIMEOUT_SECONDS + 1)
            await db.commit()
        socket.send({"type": "websocket.receive", **message})
        assert socket.receive_json() == {"type": "writer_lost"}
    assert hub.writes == hub.resizes == [] and await current_writers(env) == []


async def test_busy_owner_tab_and_emergency_takeover(env, terminal_client):
    client, hub = terminal_client
    owner = headers(env)
    emergency = {"X-Synth-City-Operator-Token": env.signin.operator_token}
    with connect(client, issue(client, owner, "type"), "type") as first:
        first.receive_bytes()
        first_subscriber = next(iter(hub.watchers.values()))
        assert mode(first, False) == {"type": "mode", "readOnly": False}
        with connect(client, issue(client, owner, "type"), "type") as second:
            second.receive_bytes()
            assert second.receive_json() == {"type": "writer_status", "busy": True}
            assert mode(second, False) == {"type": "writer_busy", "holder": "the owner's terminal"}
            assert mode(first, True) == {"type": "mode", "readOnly": True}
            second_subscriber = next(subscriber for subscriber in hub.watchers.values() if subscriber is not first_subscriber)
            client.portal.call(second_subscriber.offer, {"type": "ping"})
            assert second.receive_json() == {"type": "ping"}
            assert second.receive_json() == {"type": "writer_status", "busy": False}
        assert mode(first, False) == {"type": "mode", "readOnly": False}
        first.send_json({"type": "resize", "cols": 120, "rows": 40})
        assert first.receive_json() == {"type": "fixture_resized", "done": True}
        with connect(client, issue(client, emergency, "type"), "type") as operator:
            operator.receive_bytes()
            assert mode(operator, False) == {"type": "mode", "readOnly": False}
            assert first.receive_json() == {"type": "writer_lost"} and not hub.still_typing()
            first.send_bytes(b"fixture discarded")
            assert mode(first, True) == {"type": "mode", "readOnly": True}
            client.portal.call(first_subscriber.offer, b"fixture watch output")
            assert first.receive_bytes() == b"fixture watch output"
            assert hub.writes == []
            assert [row.holder_kind for row in await current_writers(env)] == ["emergency"]
    assert await current_writers(env) == []
    async with env.sessions() as db:
        attaches = (await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "supervisor_terminal.attach",
        ).order_by(FactoryAuditEvent.id))).all()
    assert [row.after_values["break_glass"] for row in attaches] == [False, False, True]


async def chat_takes_the_pane(env):
    async with env.sessions() as db:
        await writer.acquire(db, session_id=1, holder_kind="chat", holder_ref="chat-1", user_id=OWNER,
                             now=datetime.utcnow(), actor=audit.derive_actor(actor_kind="system"))


def during_the_wait(monkeypatch, step):
    """Run ``step`` in place of the first pause. It uses its own database session, so an open transaction would show."""
    pauses = []

    async def pause(seconds):
        pauses.append(seconds)
        if len(pauses) == 1:
            await step()

    monkeypatch.setattr(writer, "_pause", pause)
    return pauses


async def end_chat(env):
    async with env.sessions() as db:
        await writer.release_ref(db, 1, holder_ref="chat-1", reason="done", now=datetime.utcnow(),
                                 actor=audit.derive_actor(actor_kind="system"))


async def test_type_mode_waits_for_a_chat_holder(env, terminal_client, monkeypatch):
    client, hub = terminal_client
    await chat_takes_the_pane(env)
    waiting, typed = asyncio.Event(), Event()

    async def step():
        waiting.set()
        assert await asyncio.to_thread(typed.wait, 5)
        assert hub.writes == []
        await end_chat(env)

    pauses = during_the_wait(monkeypatch, step)
    with connect(client, issue(client, headers(env), "type"), "type") as socket:
        socket.receive_bytes()
        socket.send_json({"type": "mode", "readOnly": False})
        socket.send_bytes(b"typed while waiting")
        typed.set()
        assert socket.receive_json() == {"type": "mode", "readOnly": False}
        assert socket.receive_json() == {"type": "fixture_written"}
        assert hub.writes == [("text", "typed while waiting")]
        assert waiting.is_set() and len(pauses) == 1
        assert [row.holder_kind for row in await current_writers(env)] == ["terminal"]


async def test_access_that_ends_during_the_wait_takes_no_reservation(env, terminal_client, monkeypatch):
    client, _ = terminal_client
    await chat_takes_the_pane(env)

    async def step():
        async with env.sessions() as db:
            (await db.get(UserSession, env.session_ids[OWNER])).revoked_at = datetime.utcnow()
            await db.commit()
        await end_chat(env)

    during_the_wait(monkeypatch, step)
    with connect(client, issue(client, headers(env), "type"), "type") as socket:
        socket.receive_bytes()
        socket.send_json({"type": "mode", "readOnly": False})
        assert_closed(socket, 4401, "access_ended")
    async with env.sessions() as db:
        assert (await db.scalars(select(SupervisorWriterReservation.holder_kind))).all() == ["chat"]


async def test_the_emergency_key_does_not_wait_for_chat(env, terminal_client, monkeypatch):
    client, _ = terminal_client
    await chat_takes_the_pane(env)
    pauses = during_the_wait(monkeypatch, lambda: pytest.fail("The emergency key waited"))
    identity = {"X-Synth-City-Operator-Token": env.signin.operator_token}
    with connect(client, issue(client, identity, "type"), "type") as socket:
        socket.receive_bytes()
        assert mode(socket, False) == {"type": "mode", "readOnly": False}
        assert [row.holder_kind for row in await current_writers(env)] == ["emergency"] and pauses == []


async def test_writer_heartbeat_and_real_signout_send_closed_and_release(env, terminal_client, monkeypatch):
    client, hub = terminal_client
    held = Event()
    hold = writer.hold
    heartbeat_seconds = writer.WRITER_HEARTBEAT_SECONDS
    renewals = 0

    async def observe_hold(*args, **kwargs):
        nonlocal renewals
        result = await hold(*args, **kwargs)
        if result:
            renewals += 1
        if renewals == 2:
            monkeypatch.setattr(writer, "WRITER_HEARTBEAT_SECONDS", heartbeat_seconds)
            held.set()
        return result

    monkeypatch.setattr(writer, "hold", observe_hold)
    monkeypatch.setattr(writer, "WRITER_HEARTBEAT_SECONDS", 0.02)
    owner = headers(env)
    with connect(client, issue(client, owner, "type"), "type") as socket:
        socket.receive_bytes()
        assert mode(socket, False) == {"type": "mode", "readOnly": False}
        assert await asyncio.to_thread(held.wait, 3)
        assert client.post("/api/v1/auth/sign-out", headers=owner).status_code == 204
        assert_closed(socket, 4401, "access_ended")
    assert await current_writers(env) == []
    assert hub.watchers == {}


@pytest.mark.parametrize("reason", ["sign_out", "director_removed"])
async def test_idle_watcher_is_revoked_without_terminal_input(env, terminal_client, reason):
    client, hub = terminal_client
    identity = headers(env, ADMIN if reason == "sign_out" else BOTH)

    async def remove_one_directorship():
        async with env.sessions() as db:
            await remove_director(db, Principal(OWNER, "member", "session", "api"), 2, BOTH)
            await db.commit()

    with connect(client, issue(client, identity)) as socket:
        assert socket.receive_bytes() == b"fixture snapshot"
        if reason == "sign_out":
            assert client.post("/api/v1/auth/sign-out", headers=identity).status_code == 204
        else:
            client.portal.call(remove_one_directorship)
        await asyncio.wait_for(asyncio.to_thread(assert_closed, socket, 4401, "access_ended"), timeout=10)
        assert hub.watchers == {}


@pytest.mark.parametrize("stalled_operation", ["send_json", "close"])
async def test_stalled_final_delivery_cannot_delay_cleanup(env, terminal_client, monkeypatch, stalled_operation):
    client, hub = terminal_client
    entered, ended = Event(), Event()
    unblock = asyncio.Event()
    send_json = WebSocket.send_json

    async def stall():
        entered.set()
        try:
            await unblock.wait()
        finally:
            ended.set()

    async def block_send(socket, data, *args, **kwargs):
        if data.get("type") == "closed":
            await stall()
        else:
            await send_json(socket, data, *args, **kwargs)

    async def block_close(socket, *args, **kwargs):
        await stall()

    monkeypatch.setattr(routes, "_TERMINAL_CLOSE_SECONDS", 0.1)
    monkeypatch.setattr(WebSocket, stalled_operation, block_send if stalled_operation == "send_json" else block_close)
    with connect(client, issue(client, headers(env), "type"), "type") as socket:
        assert socket.receive_bytes() == b"fixture snapshot"
        assert mode(socket, False) == {"type": "mode", "readOnly": False}
        subscriber = next(iter(hub.watchers.values()))
        try:
            client.portal.call(subscriber.close, pane_hub.PANE_GONE_CODE, pane_hub.PANE_GONE_REASON)
            assert await asyncio.to_thread(entered.wait, 3)
            assert await current_writers(env) == [] and hub.watchers == {}
            async with env.sessions() as db:
                detach = await db.scalar(select(FactoryAuditEvent).where(
                    FactoryAuditEvent.event_kind == "supervisor_terminal.detach",
                ))
            assert detach is not None
            assert await asyncio.to_thread(ended.wait, 3)
        finally:
            client.portal.call(unblock.set)


@pytest.mark.parametrize("case", ["wrong_purpose", "wrong_session", "expired", "replay", "origin", "revoked"])
async def test_invalid_tickets_send_closed_without_a_subscription(env, terminal_client, case, monkeypatch):
    client, hub = terminal_client
    owner = headers(env)
    token = issue(client, owner)
    purpose, session_id, options = "watch", 1, {}
    code, reason = 4401, "access_ended"
    if case == "wrong_purpose":
        purpose = "type"
    elif case == "wrong_session":
        session_id = 2
        async with env.sessions() as db:
            previous = await db.get(SupervisorSession, 1)
            previous.state = "stopped"
            previous.ended_at = datetime.utcnow()
            await db.flush()
            db.add(SupervisorSession(
                id=session_id, actor_id=previous.actor_id, owner_user_id=previous.owner_user_id,
                preset_id=previous.preset_id, scope_id=previous.scope_id, provider=previous.provider,
                state="running", pane_id=previous.pane_id, pane_pid=previous.pane_pid,
                pane_proc_start=previous.pane_proc_start,
            ))
            await db.commit()
    elif case == "expired":
        monkeypatch.setattr(routes._terminal_tickets, "_ttl_seconds", -1)
    elif case == "origin":
        options = {"headers": {"Origin": "https://unrelated.invalid"}}
        code, reason = 4403, "invalid_origin"
    elif case == "replay":
        with connect(client, token) as allowed:
            allowed.receive_bytes()
    elif case == "revoked":
        assert client.post("/api/v1/auth/sign-out", headers=owner).status_code == 204
    with connect(client, token, purpose, session_id, **options) as refused:
        assert_closed(refused, code, reason)
    assert hub.watchers == {} and hub.writes == []
    assert hub.subscriptions == (1 if case == "replay" else 0)


@pytest.mark.parametrize(("code", "reason", "expected_code", "expected_reason"), [
    (pane_hub.PANE_GONE_CODE, pane_hub.PANE_GONE_REASON, pane_hub.PANE_GONE_CODE, pane_hub.PANE_GONE_REASON),
    (1000, "terminal_ended", 1011, "terminal_ended"),
])
async def test_hub_closure_preserves_control_frame_order(env, terminal_client, code, reason, expected_code, expected_reason):
    client, hub = terminal_client
    with connect(client, issue(client, headers(env), "type"), "type") as socket:
        socket.receive_bytes()
        assert mode(socket, False) == {"type": "mode", "readOnly": False}
        subscriber = next(iter(hub.watchers.values()))
        client.portal.call(subscriber.close, code, reason)
        assert_closed(socket, expected_code, expected_reason)
    assert await current_writers(env) == [] and hub.watchers == {}


async def test_unexpected_terminal_task_end_has_a_reason(env, terminal_client, monkeypatch):
    client, hub = terminal_client
    stop_reading = asyncio.Event()

    async def finish_receive(_connection):
        await stop_reading.wait()

    monkeypatch.setattr(routes._TerminalConnection, "receive", finish_receive)
    with connect(client, issue(client, headers(env))) as socket:
        assert socket.receive_bytes() == b"fixture snapshot"
        client.portal.call(stop_reading.set)
        assert_closed(socket, 1011, "terminal_ended")
    assert hub.watchers == {}


async def test_ticket_role_and_mobile_limits(env, terminal_client):
    client, _ = terminal_client
    path = f"{PATH}/1/terminal-ticket"
    issue(client, headers(env, ADMIN))
    assert client.get(path, params={"purpose": "type"}, headers=headers(env, ADMIN)).json() == {
        "detail": "supervisor_terminal_not_allowed",
    }
    assert client.get(path, headers=headers(env, ONE)).status_code == 403
    async with env.sessions() as db:
        mobile = await create_session(db, OWNER, "mobile", None)
        await db.commit()
    identity = {USER_SESSION_HEADER: mobile}
    issue(client, identity)
    response = client.get(path, params={"purpose": "type"}, headers=identity)
    assert response.status_code == 403 and response.json() == {"detail": "supervisor_control_required"}


async def test_type_ticket_needs_control(env, terminal_client):
    client, hub = terminal_client
    async with env.sessions() as db:
        phones = {user: {USER_SESSION_HEADER: await create_session(db, user, "mobile", None, supervisor_control=True)}
                  for user in (OWNER, ADMIN)}
        await db.commit()
    with connect(client, issue(client, phones[OWNER], "type"), "type") as socket:
        assert socket.receive_bytes() == b"fixture snapshot"
        assert mode(socket, False) == {"type": "mode", "readOnly": False}
        socket.send_bytes(b"fixture input")
        assert socket.receive_json() == {"type": "fixture_written"}
    assert hub.writes == [("text", "fixture input")]
    for identity, detail in (
        (phones[ADMIN], "supervisor_terminal_not_allowed"),  # control reaches only the owner's own Supervisor
        ({**phones[OWNER], "X-Synth-City-Operator-Token": env.signin.operator_token}, "mixed_credentials"),
    ):
        response = client.get(f"{PATH}/1/terminal-ticket", params={"purpose": "type"}, headers=identity)
        assert response.status_code == 403 and response.json() == {"detail": detail}


@pytest.mark.parametrize(("extra", "known"), [("&sizes=1", True), ("", False), ("&sizes=0", False), ("&sizes=yes", False)])
async def test_only_a_client_that_says_so_knows_the_size(env, terminal_client, extra, known):
    client, hub = terminal_client
    with connect(client, issue(client, headers(env)), extra=extra) as socket:
        socket.receive_bytes()
    assert hub.knows_sizes == [known]


async def test_an_old_client_that_types_never_changes_the_size(env, terminal_client, monkeypatch):
    client, hub = terminal_client
    monkeypatch.setattr(routes, "OLD_VIEWER_SECONDS", 0.1)
    monkeypatch.setattr(routes, "RESIZE_RETRY_SECONDS", 0.05)
    with connect(client, issue(client, headers(env), "type"), "type", extra="") as socket:
        socket.receive_bytes()
        assert mode(socket, False) == {"type": "mode", "readOnly": False}
        socket.send_json({"type": "resize", "cols": 120, "rows": 40})
        socket.send_bytes(b"fixture input")
        assert socket.receive_json() == {"type": "fixture_written"}
        await asyncio.sleep(0.3)
        assert mode(socket, True) == {"type": "mode", "readOnly": True}
    assert hub.resizes == [] and hub.writes == [("text", "fixture input")]


async def test_a_key_needs_the_open_connection_and_its_own_reservation(env, terminal_client):
    client, hub = terminal_client
    with connect(client, issue(client, headers(env), "type"), "type") as socket:
        socket.receive_bytes()
        for ends in (False, True):
            assert mode(socket, False) == {"type": "mode", "readOnly": False}
            socket.send_bytes(b"a")
            assert socket.receive_json() == {"type": "fixture_written"} and hub.still_typing()
            if not ends:
                assert mode(socket, True) == {"type": "mode", "readOnly": True} and not hub.still_typing()
        one = next(iter(routes._terminal_connections.values()))  # ended, but not cleaned up yet:
        assert client.portal.call(lambda: (one.end(1001, "end"), bool(one.reservation), hub.still_typing())) == (None, True, False)


async def test_only_the_person_who_types_changes_the_size(env, terminal_client):
    client, hub = terminal_client
    size = {"type": "resize", "cols": 120, "rows": 40}
    owner = headers(env)
    with connect(client, issue(client, owner)) as watcher, connect(client, issue(client, owner, "type"), "type") as first:
        watcher.receive_bytes()
        first.receive_bytes()
        watcher.send_json(size)
        assert mode(watcher, True) == {"type": "mode", "readOnly": True}
        first.send_json(size)  # not typing yet
        assert mode(first, False) == {"type": "mode", "readOnly": False}
        with connect(client, issue(client, owner, "type"), "type") as second:
            second.receive_bytes()
            assert second.receive_json() == {"type": "writer_status", "busy": True}
            second.send_json(size)
            assert mode(second, False) == {"type": "writer_busy", "holder": "the owner's terminal"}
        for wrong in ({"cols": 120}, {"cols": "120", "rows": 40}, {"cols": 120.5, "rows": 40}, {"cols": True, "rows": 40},
                      {"cols": 0, "rows": 40}, {"cols": 120, "rows": -1}, {"cols": None, "rows": None}):
            first.send_json({"type": "resize", **wrong})
        assert mode(first, True) == {"type": "mode", "readOnly": True}
        first.send_json(size)  # not typing any more
        assert mode(first, False) == {"type": "mode", "readOnly": False}
        assert hub.resizes == []
        first.send_json(size)
        assert first.receive_json() == {"type": "fixture_resized", "done": True}
        one = next(one for one in routes._terminal_connections.values() if one.reservation)  # ended, but not cleaned up yet:
        assert client.portal.call(lambda: (one.end(1001, "end"), bool(one.reservation), hub.still_typing())) == (None, True, False)
    assert hub.resizes == [(120, 40, False)]


async def test_the_size_waits_for_an_old_client_only_for_its_time(env, terminal_client, monkeypatch):
    """A drag of the window does not start the time again, and nothing is asked once the size is there."""
    client, hub = terminal_client
    assert (routes.OLD_VIEWER_SECONDS, routes.RESIZE_RETRY_SECONDS) == (60, 5)
    monkeypatch.setattr(routes, "OLD_VIEWER_SECONDS", 0.6)
    monkeypatch.setattr(routes, "RESIZE_RETRY_SECONDS", 0.1)
    hub.old_viewers = True
    with connect(client, issue(client, headers(env), "type"), "type") as socket:
        socket.receive_bytes()
        assert mode(socket, False) == {"type": "mode", "readOnly": False}
        started = time.monotonic()
        for cols in (120, 130):
            socket.send_json({"type": "resize", "cols": cols, "rows": 40})
            assert socket.receive_json() == {"type": "fixture_resized", "done": False}
        while not socket.receive_json()["done"]:
            pass
        waited = time.monotonic() - started
        asked = len(hub.resizes)
        assert mode(socket, True) == {"type": "mode", "readOnly": True}
    assert waited >= 0.6 and hub.resizes[-1] == (130, 40, True)
    assert asked == len(hub.resizes) >= 4 and not any(end for *_, end in hub.resizes[:-1])


async def test_a_waiting_size_is_forgotten_when_typing_stops(env, terminal_client, monkeypatch):
    client, hub = terminal_client
    monkeypatch.setattr(routes, "RESIZE_RETRY_SECONDS", 0.05)
    hub.old_viewers = True
    with connect(client, issue(client, headers(env), "type"), "type") as socket:
        socket.receive_bytes()
        assert mode(socket, False) == {"type": "mode", "readOnly": False}
        socket.send_json({"type": "resize", "cols": 120, "rows": 40})
        assert socket.receive_json() == {"type": "fixture_resized", "done": False}
        socket.send_json({"type": "mode", "readOnly": True})
        while socket.receive_json()["type"] != "mode":
            pass
        asked = len(hub.resizes)
        assert mode(socket, False) == {"type": "mode", "readOnly": False}
        await asyncio.sleep(0.2)
        assert mode(socket, True) == {"type": "mode", "readOnly": True}
        assert len(hub.resizes) == asked
