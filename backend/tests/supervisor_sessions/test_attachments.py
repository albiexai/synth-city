"""Supervisor attachment routes with isolated storage, identities, and panes."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from anyio import CancelScope
from fastapi import HTTPException
from sqlalchemy import select, text

from app.api.v1 import supervisor_sessions as routes
from app.api.v1.read_authority import ActorReadIdentity
from app.config import settings
from app.database import _run_sqlite_compat_migrations
from app.models.database import (
    AgentPaneBinding, AgentTeamSlot, MailAgentSession, MailExternalActor, MailTeamMember, SupervisorSession,
    SupervisorWriterReservation, UserSession,
)
from app.services.agent_bridge import terminal_access
from app.services.agent_bridge.attachments import AttachmentNotFound, agent_bridge_attachment_service
from app.services.agent_mail_service import agent_mail_service
from app.services.bridge_terminal_tokens import TicketPrincipal
from app.services.external_agent_mail_service import external_agent_mail_service
from app.services.principal import Principal
from app.services.supervisor_sessions import pane_hub, writer
from app.services.user_sessions import USER_SESSION_HEADER, create_session
from tests.supervisor_sessions.test_pane_hub import FakeProbe, FakeTmux, layout
from tests.supervisor_sessions.test_terminal_authority import ADMIN, BOTH, OWNER, PID, START, env, signin_config
from tests.supervisor_sessions.test_terminal_route import (
    PATH, chat_takes_the_pane, connect, current_writers, during_the_wait, end_chat, headers, issue, mobile_config, mode,
    terminal_client,
)
from tests.test_agent_bridge_attachments import PNG_BYTES

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant, pytest.mark.usefixtures("signin_config")]
ATTACHMENTS = f"{PATH}/1/attachments"


@pytest.fixture
def attachment_root(tmp_path, monkeypatch):
    root = tmp_path / "attachments"
    monkeypatch.setattr(settings, "bridge_attachment_dir", str(root))
    monkeypatch.setattr(settings, "bridge_attachment_agent_root", None)
    monkeypatch.setattr(settings, "bridge_attachment_max_bytes", 1024)
    monkeypatch.setattr(settings, "bridge_attachment_max_per_session_per_day", 10)

    def unexpected_discovery():
        pytest.fail("Supervisor attachments must use the recorded session")

    monkeypatch.setattr("app.services.agent_bridge.attachments.discover_agent_sessions", unexpected_discovery)
    return root


@pytest_asyncio.fixture
async def bound_pane(env, terminal_client, layout, monkeypatch):
    async with env.sessions() as db:
        record = await db.get(SupervisorSession, 1)
        record.pane_id, record.pane_pid, record.boot_id = "%4", 42, FakeProbe.boot
        await db.commit()
    transport, probe = FakeTmux(), FakeProbe()
    hub = pane_hub.PaneHub(record, layout, session_factory=env.sessions, tmux=transport, probe=probe)
    monkeypatch.setattr(pane_hub, "get_pane_hub", lambda _: hub)
    return SimpleNamespace(transport=transport, probe=probe, hub=hub)


def revoke_signin_after_buffer_load(env, transport, monkeypatch):
    run = transport.run

    async def revoke_after_buffer_load(*args, stdin=None):
        result = await run(*args, stdin=stdin)
        if args[0] == "load-buffer":
            async with env.sessions() as db:
                signed_in = await db.get(UserSession, env.session_ids[OWNER])
                signed_in.revoked_at = datetime.utcnow()
                await db.commit()
        return result

    monkeypatch.setattr(transport, "run", revoke_after_buffer_load)


def upload(client, identity, path=ATTACHMENTS, **form):
    return client.post(path, headers=identity, files={"file": ("screen.png", PNG_BYTES, "image/png")}, data=form)


@pytest.mark.parametrize("emergency", [False, True])
async def test_attachment_lifecycle(env, terminal_client, attachment_root, emergency):
    client, _ = terminal_client
    identity = {"X-Synth-City-Operator-Token": env.signin.operator_token} if emergency else headers(env)
    response = upload(client, identity)
    assert response.status_code == 200
    item = response.json()
    path = Path(item["agent_path"])
    assert path.is_relative_to(attachment_root)
    assert path.read_bytes() == PNG_BYTES
    assert client.get(ATTACHMENTS, headers=identity).json() == {"attachments": [item]}
    second = upload(client, identity).json()
    assert second["agent_path"] != item["agent_path"]
    assert client.delete(f"{ATTACHMENTS}/{item['id']}", headers=identity).json()["deleted"]
    assert not path.exists()
    assert Path(second["agent_path"]).read_bytes() == PNG_BYTES


@pytest.mark.parametrize("watcher", [ADMIN, BOTH])
async def test_watchers_cannot_manage_attachments(env, terminal_client, attachment_root, watcher):
    client, _ = terminal_client
    item = upload(client, headers(env)).json()
    identity = headers(env, watcher)
    for response in (
        upload(client, identity),
        client.get(ATTACHMENTS, headers=identity),
        client.delete(f"{ATTACHMENTS}/{item['id']}", headers=identity),
    ):
        assert response.status_code == 403
        assert response.json() == {"detail": "supervisor_session_not_owner"}
    assert client.get(ATTACHMENTS, headers=headers(env)).json() == {"attachments": [item]}


@pytest.mark.parametrize("kind", ["mail", "external", "supervisor_pane", "none"])
async def test_attachment_handler_refuses_non_user_identity(env, kind):
    identity = {
        "mail": MailAgentSession(source="mcp"),
        "external": ActorReadIdentity(env.actor_id, frozenset({1})),
        "supervisor_pane": Principal(OWNER, "member", "supervisor_pane", "supervisor_pane",
                                     supervisor_actor_id=env.actor_id),
        "none": None,
    }[kind]
    async with env.sessions() as db:
        with pytest.raises(HTTPException) as error:
            await routes._attachment_session(db, 1, identity)
    assert (error.value.status_code, error.value.detail) == (403, "supervisor_session_not_owner")
    assert await current_writers(env) == []


async def test_attachment_handler_requires_live_owner_type_authority(env):
    session_id = env.session_ids[OWNER]
    identity = Principal(OWNER, "member", "session", "api", session_id=session_id)
    async with env.sessions() as db:
        await routes._attachment_session(db, 1, identity)
        signed_in = await db.get(UserSession, session_id)
        signed_in.revoked_at = datetime.utcnow()
        await db.commit()
        with pytest.raises(HTTPException) as error:
            await routes._attachment_session(db, 1, identity)
    assert (error.value.status_code, error.value.detail) == (403, "supervisor_session_not_owner")


async def test_attachment_routes_refuse_a_missing_session(env, terminal_client, attachment_root):
    client, _ = terminal_client
    identity = headers(env)
    missing = f"{PATH}/999/attachments"
    for response in (
        upload(client, identity, missing),
        client.get(missing, headers=identity),
        client.delete(f"{missing}/1", headers=identity),
        client.post(f"{missing}/1/paste", headers=identity, json={}),
    ):
        assert response.status_code == 403
        assert response.json() == {"detail": "supervisor_session_not_owner"}
    assert await current_writers(env) == []
    assert not attachment_root.exists()


async def test_attachment_service_refuses_a_missing_supervisor_session(env, attachment_root):
    async with env.sessions() as db:
        with pytest.raises(ValueError, match="^Supervisor session not found$"):
            await agent_bridge_attachment_service.create_attachment(
                db, target="supervisor-session:999", supervisor_session_id=999, content=PNG_BYTES,
            )
    assert not attachment_root.exists()


async def test_restart_has_separate_attachments_and_daily_limit(env, terminal_client, attachment_root, monkeypatch):
    client, _ = terminal_client
    identity = headers(env)
    monkeypatch.setattr(settings, "bridge_attachment_max_per_session_per_day", 1)
    item = upload(client, identity).json()
    quota = upload(client, identity)
    assert quota.status_code == 400
    assert quota.json() == {"detail": "Daily attachment limit reached for this session"}
    async with env.sessions() as db:
        old = await db.get(SupervisorSession, 1)
        old.ended_at = old.created_at
        old.state = "ended"
        db.add(SupervisorSession(id=2, actor_id=old.actor_id, owner_user_id=old.owner_user_id,
                                 preset_id=old.preset_id, scope_id=old.scope_id, provider=old.provider, state="running"))
        await db.commit()
    new_path = f"{PATH}/2/attachments"
    assert client.get(new_path, headers=identity).json() == {"attachments": []}
    for refusal in (
        client.delete(f"{new_path}/{item['id']}", headers=identity),
        client.post(f"{new_path}/{item['id']}/paste", headers=identity, json={}),
    ):
        assert refusal.status_code == 404
        assert refusal.json() == {"detail": "supervisor_attachment_missing"}
    assert await current_writers(env) == []
    assert upload(client, identity, new_path).status_code == 200
    new_quota = upload(client, identity, new_path)
    assert new_quota.status_code == 400
    assert new_quota.json() == quota.json()
    assert client.get(ATTACHMENTS, headers=identity).json() == {"attachments": [item]}


async def test_legacy_attachment_access_stays_fenced(env, terminal_client, attachment_root, monkeypatch):
    from app.api.v1.agent_bridge.router import _terminal_tokens

    client, _ = terminal_client
    item = upload(client, headers(env)).json()
    async with env.sessions() as db:
        assert await agent_bridge_attachment_service.list_attachments(db, target=item["target"]) == []
        with pytest.raises(AttachmentNotFound):
            await agent_bridge_attachment_service.delete_attachment(
                db, target=item["target"], attachment_id=item["id"],
            )

    monkeypatch.setattr(terminal_access, "_resolve_legacy_session", lambda _: "synth-supervisor-1")
    target = "synth-supervisor-1:0.0"
    base = f"/api/v1/agent-bridge/sessions/{target}/attachments"
    for method, path, body in (
        ("POST", base, {"files": {"file": ("screen.png", PNG_BYTES, "image/png")}}),
        ("GET", base, {}),
        ("DELETE", f"{base}/{item['id']}", {}),
        ("POST", f"{base}/{item['id']}/paste", {"json": {}}),
    ):
        token = _terminal_tokens.issue(target, "attachment", principal=TicketPrincipal(ADMIN, None, True))
        response = client.request(method, path, headers={
            "X-Synth-City-Terminal-Token": token,
            "X-Synth-City-Operator-Token": env.signin.operator_token,
        }, **body)
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "supervisor_pane_fenced"
    assert Path(item["agent_path"]).is_file()


async def test_sqlite_upgrade_preserves_legacy_attachment(env):
    async with env.sessions() as db:
        conn = await db.connection()
        await conn.execute(text("DROP TABLE bridge_session_attachments"))
        await conn.execute(text("CREATE TABLE bridge_session_attachments (id INTEGER PRIMARY KEY, target TEXT)"))
        await conn.execute(text("INSERT INTO bridge_session_attachments (id, target) VALUES (9, 'legacy')"))
        await _run_sqlite_compat_migrations(conn)
        await _run_sqlite_compat_migrations(conn)
        rows = (await conn.execute(text("SELECT id, target, supervisor_session_id FROM bridge_session_attachments"))).all()
        assert rows == [(9, "legacy", None)]
        foreign_keys = (await conn.execute(text("PRAGMA foreign_key_list(bridge_session_attachments)"))).all()
        assert [(key[2], key[3], key[4]) for key in foreign_keys] == [
            ("supervisor_sessions", "supervisor_session_id", "id"),
        ]


@pytest.mark.parametrize("emergency", [False, True])
async def test_paste_is_literal_and_releases_writer(env, terminal_client, attachment_root, bound_pane, emergency):
    client, _ = terminal_client
    identity = {"X-Synth-City-Operator-Token": env.signin.operator_token} if emergency else headers(env)
    item = upload(client, identity).json()
    transport = bound_pane.transport
    marker = "fixture \x1b; #{literal}"
    path = f"{ATTACHMENTS}/{item['id']}/paste"
    response = client.post(path, headers=identity, json={"prefix": marker + " ", "submit": True})
    assert response.status_code == 200
    assert response.json() == {"pasted": True, "submitted": True, "target": item["target"]}
    assert [data for _, data in transport.calls if data is not None] == [
        f"{marker} {item['prompt_text']}".encode()
    ]
    assert all(marker not in arg for argv, _ in transport.calls for arg in argv)
    assert [argv[5] for argv, _ in transport.calls if argv[0] == "if-shell" and "send-keys" in argv[5]] == [
        "send-keys -t %4 Enter",
    ]
    async with env.sessions() as db:
        reservations = (await db.scalars(select(SupervisorWriterReservation))).all()
    assert [(row.holder_kind, row.release_reason) for row in reservations] == [("paste", "done")]


async def test_attachment_waits_for_a_chat_holder(env, terminal_client, attachment_root, bound_pane, monkeypatch):
    client, _ = terminal_client
    identity = headers(env)
    item = upload(client, identity).json()
    await chat_takes_the_pane(env)

    async def step():
        assert bound_pane.transport.calls == []
        await end_chat(env)

    pauses = during_the_wait(monkeypatch, step)
    response = client.post(f"{ATTACHMENTS}/{item['id']}/paste", headers=identity, json={"submit": True})
    assert (response.status_code, len(pauses)) == (200, 1)
    assert [data for _, data in bound_pane.transport.calls if data is not None] == [item["prompt_text"].encode()]
    async with env.sessions() as db:
        reservations = (await db.scalars(select(SupervisorWriterReservation))).all()
    assert [(row.holder_kind, row.release_reason) for row in reservations] == [("chat", "done"), ("paste", "done")]


async def test_a_cancelled_wait_leaves_no_reservation(env, monkeypatch):
    await chat_takes_the_pane(env)
    kept_waiting = []
    with CancelScope() as request:  # A request ends this way, and a shield would keep it waiting.
        async def step():
            request.cancel()
            try:
                await asyncio.wait_for(asyncio.Event().wait(), 1)
            except TimeoutError:
                kept_waiting.append(True)
                raise

        during_the_wait(monkeypatch, step)
        async with routes._paste_reservation(1, TicketPrincipal(OWNER, env.session_ids[OWNER], False), None):
            pytest.fail("The paste took the pane from a chat message")
    assert request.cancelled_caught and not kept_waiting
    assert [row.holder_kind for row in await current_writers(env)] == ["chat"]


async def test_invalid_paste_prompt_does_not_acquire_writer(env, terminal_client, attachment_root):
    client, hub = terminal_client
    identity = headers(env)
    item = upload(client, identity).json()
    path = f"{ATTACHMENTS}/{item['id']}/paste"
    response = client.post(path, headers=identity, json={"prefix": "x" * 4000})
    assert response.status_code == 400
    assert response.json() == {"detail": "Attachment prompt is too long"}
    assert hub.writes == []
    async with env.sessions() as db:
        assert (await db.scalars(select(SupervisorWriterReservation))).all() == []


@pytest.mark.parametrize(("pane_state", "detail", "release_reason"), [
    ("copy_mode", "pane_busy", "done"),
    ("gone", "supervisor_pane_gone", "session_ended"),
])
async def test_paste_pane_refusal_releases_writer(
    env, terminal_client, attachment_root, bound_pane, pane_state, detail, release_reason,
):
    client, _ = terminal_client
    identity = headers(env)
    item = upload(client, identity).json()
    transport = bound_pane.transport
    if pane_state == "copy_mode":
        transport.pane = replace(transport.pane, pane_in_mode=1)
    else:
        bound_pane.probe.start = "different-start"
    response = client.post(f"{ATTACHMENTS}/{item['id']}/paste", headers=identity, json={"submit": True})
    assert response.status_code == 409
    assert response.json() == {"detail": detail}
    assert all(data is None for _, data in transport.calls)
    async with env.sessions() as db:
        reservations = (await db.scalars(select(SupervisorWriterReservation))).all()
    assert [(row.holder_kind, row.release_reason) for row in reservations] == [("paste", release_reason)]


@pytest.mark.parametrize(("requested_session", "purpose"), [(2, "type"), (1, "watch")])
async def test_paste_connection_checks_scope_and_purpose_before_holding(env, monkeypatch, requested_session, purpose):
    principal = TicketPrincipal(OWNER, env.session_ids[OWNER], False)
    connection_id = "a" * 64
    connection = SimpleNamespace(session=SimpleNamespace(id=1), principal=principal, purpose=purpose, hold=AsyncMock())
    monkeypatch.setitem(routes._terminal_connections, connection_id, connection)
    with pytest.raises(writer.WriterLost):
        async with routes._paste_reservation(requested_session, principal, connection_id):
            pytest.fail("A connection with the wrong session or purpose became a writer")
    connection.hold.assert_not_awaited()


async def test_paste_requires_the_callers_live_connection(env, terminal_client, attachment_root):
    client, hub = terminal_client
    identity = headers(env)
    item = upload(client, identity).json()
    path = f"{ATTACHMENTS}/{item['id']}/paste"
    ticket_path = f"{PATH}/1/terminal-ticket"
    first = client.get(ticket_path, params={"purpose": "type"}, headers=identity).json()
    second = client.get(ticket_path, params={"purpose": "type"}, headers=identity).json()
    assert first["connection_id"] not in (first["token"], second["connection_id"])
    async with env.sessions() as db:
        other_session = await create_session(db, OWNER, "browser", None)
        await db.commit()
    with connect(client, first["token"], "type") as socket:
        socket.receive_bytes()
        read_only = client.post(path, headers=identity, json={"connection_id": first["connection_id"]})
        assert read_only.status_code == 409
        assert read_only.json() == {"detail": "supervisor_writer_busy"}
        assert await current_writers(env) == []
        assert mode(socket, False) == {"type": "mode", "readOnly": False}
        [before] = await current_writers(env)
        for caller, payload in (
            (identity, {}),
            (identity, {"connection_id": second["connection_id"]}),
            ({USER_SESSION_HEADER: other_session}, {"connection_id": first["connection_id"]}),
            ({"X-Synth-City-Operator-Token": env.signin.operator_token}, {}),
        ):
            response = client.post(path, headers=caller, json=payload)
            assert response.status_code == 409
            assert response.json() == {"detail": "supervisor_writer_busy"}
        assert hub.writes == []
        assert client.post(path, headers=identity, json={"connection_id": first["connection_id"]}).status_code == 200
        assert hub.writes == [("text", item["prompt_text"])] and hub.still_typing()
        [after] = await current_writers(env)
        assert (after.id, after.holder_ref) == (before.id, first["connection_id"])
        assert mode(socket, True) == {"type": "mode", "readOnly": True} and not hub.still_typing()
    assert await current_writers(env) == []
    closed = client.post(path, headers=identity, json={"connection_id": first["connection_id"]})
    assert closed.status_code == 409
    assert closed.json() == {"detail": "supervisor_writer_busy"}


async def test_agent_identities_cannot_paste(env, terminal_client, attachment_root, monkeypatch):
    client, hub = terminal_client
    item = upload(client, headers(env)).json()
    mail_token = "fixture-supervisor-attachment-mail"
    actor_token = "fixture-supervisor-attachment-actor"
    async with env.sessions() as db:
        member = MailTeamMember(
            identity_key="fixture", repo_id="fixture", repo_path="/fixture", repo_name="fixture", display_name="Fixture",
        )
        db.add(member)
        await db.flush()
        slot = AgentTeamSlot(preset_id=1, display_name="Fixture", provider="claude-code", repo_id="fixture",
                             repo_path="/fixture", repo_name="fixture")
        db.add(slot)
        await db.flush()
        db.add(AgentPaneBinding(preset_id=1, slot_id=slot.id, pane_pid=PID, pane_proc_start=START))
        db.add(MailAgentSession(
            member_id=member.id, source="mcp", session_key="fixture", team_preset_id=1, team_slot_id=slot.id,
            capability_token_hash=agent_mail_service.hash_capability_token(mail_token),
            pid=PID, bound_pane_pid=PID, bound_pane_proc_start=START,
        ))
        actor = await db.get(MailExternalActor, env.actor_id)
        actor.token_hash = external_agent_mail_service._hash_token(actor_token)
        await db.commit()
    monkeypatch.setattr("app.utils.peer_process.pane_is_alive", lambda *_: True)
    path = f"{ATTACHMENTS}/{item['id']}/paste"
    for identity, status, code in (
        ({"x-synth-city-session-token": mail_token}, 403, "director_action_not_via_mail"),
        ({"Authorization": f"Bearer {actor_token}"}, 401, "signin_required"),
        (headers(env, BOTH), 403, "supervisor_session_not_owner"),
    ):
        response = client.post(path, headers=identity, json={})
        assert response.status_code == status
        detail = response.json()["detail"]
        assert (detail["code"] if isinstance(detail, dict) else detail) == code
    assert hub.writes == []
    assert await current_writers(env) == []


async def test_paste_rechecks_signin_before_using_buffer(env, terminal_client, attachment_root, bound_pane, monkeypatch):
    client, _ = terminal_client
    identity = headers(env)
    item = upload(client, identity).json()
    transport = bound_pane.transport
    revoke_signin_after_buffer_load(env, transport, monkeypatch)
    path = f"{ATTACHMENTS}/{item['id']}/paste"
    response = client.post(path, headers=identity, json={"submit": True})
    assert response.status_code == 409
    assert response.json() == {"detail": "supervisor_writer_busy"}
    assert any(argv[0] == "delete-buffer" for argv, _ in transport.calls)
    assert all("paste-buffer" not in arg and "send-keys" not in arg for argv, _ in transport.calls for arg in argv)
    assert await current_writers(env) == []


async def test_paste_rechecks_own_connection_before_using_buffer(
    env, terminal_client, attachment_root, bound_pane, monkeypatch,
):
    client, terminal = terminal_client
    identity = headers(env)
    item = upload(client, identity).json()
    transport = bound_pane.transport
    revoke_signin_after_buffer_load(env, transport, monkeypatch)
    monkeypatch.setattr(terminal, "paste_text", bound_pane.hub.paste_text)
    monkeypatch.setattr(pane_hub, "get_pane_hub", lambda _: terminal)
    ticket = client.get(f"{PATH}/1/terminal-ticket", params={"purpose": "type"}, headers=identity).json()
    with connect(client, ticket["token"], "type") as socket:
        socket.receive_bytes()
        assert mode(socket, False) == {"type": "mode", "readOnly": False}
        response = client.post(f"{ATTACHMENTS}/{item['id']}/paste", headers=identity,
                               json={"connection_id": ticket["connection_id"], "submit": True})
        assert response.status_code == 409
        assert response.json() == {"detail": "supervisor_writer_busy"}
    assert any(argv[0] == "load-buffer" for argv, _ in transport.calls)
    assert any(argv[0] == "delete-buffer" for argv, _ in transport.calls)
    assert all("paste-buffer" not in arg and "send-keys" not in arg for argv, _ in transport.calls for arg in argv)
    assert await current_writers(env) == []


@pytest.mark.parametrize("use", ["key", "paste over the connection", "paste without a connection"])
async def test_nothing_reaches_the_pane_after_a_takeover_in_the_last_wait(
        env, terminal_client, attachment_root, bound_pane, monkeypatch, use):
    """The emergency key takes over while the last check before the paste closes its database session (#3692)."""
    client, _ = terminal_client
    identity, hub, transport = headers(env), bound_pane.hub, bound_pane.transport
    item = upload(client, identity).json()
    ticket = client.get(f"{PATH}/1/terminal-ticket", params={"purpose": "type"}, headers=identity).json()
    emergency = {"X-Synth-City-Operator-Token": env.signin.operator_token}
    waiting, go_on = Event(), Event()

    @asynccontextmanager
    async def sessions():
        async with env.sessions() as db:
            yield db
        if transport.calls[-1][0][0] == "load-buffer" and not waiting.is_set():
            waiting.set()
            assert await asyncio.to_thread(go_on.wait, 10)

    def sent():
        return [args[5].split()[0] for args, _ in transport.calls
                if args[0] == "if-shell" and args[5].startswith(("paste-buffer", "send-keys"))]

    with (connect(client, ticket["token"], "type") as first, connect(client, issue(client, emergency, "type"), "type") as other,
          ThreadPoolExecutor(1) as pool):
        for socket in first, other:
            assert socket.receive_json()["type"] == "size" and socket.receive_bytes()
        if use != "paste without a connection":
            assert mode(first, False) == {"type": "mode", "readOnly": False}
        monkeypatch.setattr(hub, "_session_factory", sessions)
        if use == "key":
            first.send_bytes(b"typed too late\r")
        else:
            payload = {"submit": True} | ({"connection_id": ticket["connection_id"]} if use == "paste over the connection" else {})
            answer = pool.submit(client.post, f"{ATTACHMENTS}/{item['id']}/paste", headers=identity, json=payload)
        assert await asyncio.to_thread(waiting.wait, 10)
        assert mode(other, False) == {"type": "mode", "readOnly": False}
        if use != "paste without a connection":
            assert first.receive_json() == {"type": "writer_lost"}
        go_on.set()
        if use != "key":
            response = await asyncio.to_thread(answer.result, 10)
            assert (response.status_code, response.json()) == (409, {"detail": "supervisor_writer_busy"})
        other.send_bytes(b"\r")  # the new person's key arrives, and nothing before it
        async with asyncio.timeout(10):
            while not sent():
                await asyncio.sleep(0.01)
        assert mode(other, True) == {"type": "mode", "readOnly": True}
    assert sent() == ["send-keys"] and [args[0] for args, _ in transport.calls].count("delete-buffer") == 1
