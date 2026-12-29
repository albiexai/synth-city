"""Agent Bridge image attachment API tests."""
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models.database  # noqa: F401
from app.config import settings
from app.database import Base
from app.models.database import (
    AgentPaneBinding, AgentTeamPreset, AgentTeamSlot, BridgeSessionAttachment, MailAgentSession, MailTeamMember,
)
from app.services.agent_bridge import terminal_access
from app.services.agent_bridge.attachments import agent_bridge_attachment_service
from app.services.agent_mail_service import agent_mail_service
from tests.auth_clients import admin, anonymous, director, emergency_key, gated_app, member

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


@pytest.fixture
def gated(db):
    with gated_app(async_sessionmaker(db.bind, expire_on_commit=False)) as real_app:
        yield real_app


@pytest_asyncio.fixture
async def admin_client(gated, db):
    """An admin: the least person who gets an attachment ticket."""
    async with admin(gated, db) as caller:
        yield caller


client = admin_client


@pytest_asyncio.fixture
async def member_client(gated, db):
    async with member(gated, db) as caller:
        yield caller


@pytest_asyncio.fixture
async def anonymous_client(gated):
    """No user credential: nobody, or an agent that sends only its Mail token."""
    async with anonymous(gated) as caller:
        yield caller


@pytest.fixture(autouse=True)
def attachment_boundaries(monkeypatch, tmp_path):
    monkeypatch.setattr(terminal_access, "_resolve_legacy_session", lambda target: target.partition(":")[0])
    monkeypatch.setattr(settings, "bridge_attachment_dir", str(tmp_path / "attachments"))
    monkeypatch.setattr(settings, "bridge_attachment_agent_root", None)
    monkeypatch.setattr(settings, "bridge_attachment_max_bytes", 1024)
    monkeypatch.setattr(settings, "bridge_attachment_retention_days", 7)
    monkeypatch.setattr(settings, "bridge_attachment_max_per_session_per_day", 100)
    monkeypatch.setattr("app.utils.peer_process._run_tmux", lambda *_: None)
    monkeypatch.setattr(
        "app.services.agent_bridge.attachments.discover_agent_sessions",
        lambda: [
            {
                "tmux_target": "snazzyemail:0.0",
                "session_name": "snazzyemail",
                "provider": "claude-code",
            }
        ],
    )


async def _token(client, *, target="snazzyemail:0.0") -> str:
    response = await client.get(
        "/api/v1/agent-bridge/token",
        params={"target": target, "purpose": "attachment"},
    )
    assert response.status_code == 200
    return response.json()["token"]


@pytest.mark.asyncio
async def test_upload_image_attachment_persists_metadata_and_file(client, db):
    response = await client.post(
        "/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments",
        headers={"X-Synth-City-Terminal-Token": await _token(client)},
        files={"file": ("../../screen.png", PNG_BYTES, "image/png")},
        data={"prompt": "Please inspect\n{path}", "created_by": "test"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["target"] == "snazzyemail:0.0"
    assert body["provider"] == "claude-code"
    assert body["mime_type"] == "image/png"
    assert body["original_filename"] == "../../screen.png"
    assert "\n" not in body["prompt_text"]
    assert body["agent_path"].endswith(".png")

    attachment = await db.get(BridgeSessionAttachment, body["id"])
    assert attachment is not None
    assert attachment.created_by == "test"
    assert attachment.storage_path.endswith(".png")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_attachment_token_is_required_and_single_use(client):
    token = await _token(client)
    first = await client.get(
        "/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments",
        headers={"X-Synth-City-Terminal-Token": token},
    )
    second = await client.get(
        "/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments",
        headers={"X-Synth-City-Terminal-Token": token},
    )
    missing = await client.get("/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments")

    assert first.status_code == 200
    assert second.status_code == 401
    assert missing.status_code == 401


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_attachment_token_is_bound_to_target_and_cannot_paste_anonymously(client, anonymous_client, monkeypatch):
    token = await _token(client)
    mismatched = await client.get(
        "/api/v1/agent-bridge/sessions/other:0.0/attachments",
        headers={"X-Synth-City-Terminal-Token": token},
    )
    assert mismatched.status_code == 401

    upload = await client.post(
        "/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments",
        headers={"X-Synth-City-Terminal-Token": await _token(client)},
        files={"file": ("screen.png", PNG_BYTES, "image/png")},
    )
    assert upload.status_code == 200
    calls = []
    monkeypatch.setattr(
        "app.services.agent_bridge.attachments.subprocess.run",
        lambda args, **_kwargs: calls.append(args),
    )
    refused = await anonymous_client.post(
        f"/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments/{upload.json()['id']}/paste",
        headers={"X-Synth-City-Terminal-Token": await _token(client)},
        json={"submit": False},
    )
    assert refused.status_code == 401
    assert calls == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_image_paste_refuses_a_member(client, member_client):
    base = "/api/v1/agent-bridge/sessions/snazzyemail:0.0"
    token = {"X-Synth-City-Terminal-Token": await _token(client)}
    paste = await member_client.post(f"{base}/attachments/1/paste", json={"submit": False}, headers=token)
    assert (paste.status_code, paste.json()["detail"]["code"]) == (403, "admin_required")


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize(("bridge", "kill_handler"), [
    ("agent-bridge", "app.api.v1.agent_bridge.router.kill_session"),
    ("cc-bridge", "app.services.cc_bridge.spawn.kill_session"),
])
async def test_pane_deletion_checks_user_role(client, member_client, monkeypatch, bridge, kill_handler):
    calls = []

    def kill_session(*, session_name, cleanup_worktree):
        calls.append((session_name, cleanup_worktree))
        return {"success": True}

    monkeypatch.setattr(kill_handler, kill_session)
    path = f"/api/v1/{bridge}/sessions/synthetic:0.0"

    refused = await member_client.delete(path)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "admin_required")
    assert calls == []

    accepted = await client.delete(path, params={"cleanup_worktree": "true"})
    assert accepted.status_code == 200
    assert accepted.json() == {"success": True}
    assert calls == [("synthetic:0.0", True)]


@pytest_asyncio.fixture
async def bound_attachment(client, db, monkeypatch):
    target_names = {"snazzyemail:0.0": "snazzyemail", "other:0.0": "other"}
    monkeypatch.setattr("app.services.agent_bridge.terminal_access._resolve_legacy_session", target_names.get)
    upload = await client.post(
        "/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments",
        headers={"X-Synth-City-Terminal-Token": await _token(client)},
        files={"file": ("screen.png", PNG_BYTES, "image/png")},
    )
    assert upload.status_code == 200
    capability = "synthetic-attachment-capability"
    mate = MailTeamMember(identity_key="attachment-fixture", display_name="Attachment fixture",
                          repo_id="fixture", repo_path="/fixture", repo_name="fixture")
    team = AgentTeamPreset(name="Fixture team")
    db.add_all([mate, team])
    await db.flush()
    slot = AgentTeamSlot(preset_id=team.id, display_name="Fixture", provider="claude-code", repo_id="fixture",
                         repo_path="/fixture", repo_name="fixture")
    db.add(slot)
    await db.flush()
    # With sign-in required, an agent's token needs a slot, and its pane must be bound to that slot.
    db.add(AgentPaneBinding(preset_id=team.id, slot_id=slot.id, pane_pid=31337, pane_proc_start="123"))
    session = MailAgentSession(
        member_id=mate.id,
        team_preset_id=team.id,
        team_slot_id=slot.id,
        source="mcp",
        session_key="attachment-fixture",
        capability_token_hash=agent_mail_service.hash_capability_token(capability),
        tmux_target="snazzyemail:0.0",
        pane_id="%7",
        pid=31337,
        bound_pane_pid=31337,
        bound_pane_proc_start="123",
    )
    db.add(session)
    await db.commit()
    monkeypatch.setattr("app.utils.peer_process.pane_is_alive", lambda pid, start: (pid, start) == (31337, "123"))
    observed = [{"tmux_target": "snazzyemail:0.0", "pane_id": "%7", "pid": "31337"}]
    monkeypatch.setattr(
        "app.services.agent_bridge.discovery.discover_agent_sessions", lambda: observed,
    )
    send = Mock()
    monkeypatch.setattr(agent_bridge_attachment_service, "_send_tmux_prompt", send)
    return SimpleNamespace(
        url=f"/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments/{upload.json()['id']}/paste",
        session=session, observed=observed, send=send, capability=capability,
    )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_current_mcp_session_pastes_its_attachment_by_pane_id(client, anonymous_client, bound_attachment):
    fixture = bound_attachment
    headers = {
        "X-Synth-City-Terminal-Token": await _token(client),
        "X-Synth-City-Session-Token": fixture.capability,
    }
    response = await anonymous_client.post(fixture.url, headers=headers, json={"submit": True})
    assert response.status_code == 200
    assert response.json() == {"pasted": True, "submitted": True, "target": "snazzyemail:0.0"}
    fixture.send.assert_called_once()
    assert fixture.send.call_args.args[0] == "%7"
    assert fixture.send.call_args.kwargs == {"submit": True, "provider": "claude-code"}

    assert (await anonymous_client.post(fixture.url, headers=headers, json={"submit": True})).status_code == 401
    fixture.send.assert_called_once()


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("source", "hook"), ("tmux_target", "other:0.0"), ("pane_id", None),
    ("pid", 31338), ("bound_pane_pid", None), ("bound_pane_proc_start", None),
    ("bound_pane_proc_start", "124"), ("mailbox_status", "offline"),
])
async def test_attachment_paste_requires_current_mcp_ownership(client, gated, db, bound_attachment, field, value):
    fixture = bound_attachment
    setattr(fixture.session, field, value)
    await db.commit()
    ticket = await _token(client)
    # About the key: next to an agent's token it opens nothing more.
    async with emergency_key(gated) as keyed:
        response = await keyed.post(fixture.url, headers={
            "X-Synth-City-Terminal-Token": ticket, "X-Synth-City-Session-Token": fixture.capability,
        }, json={"submit": True})
    # The token check itself refuses a session that is offline or has lost its pane; the paste refuses the others.
    stale = field in {"bound_pane_pid", "bound_pane_proc_start", "mailbox_status"}
    expected = (401, "session_token_stale") if stale else (403, "attachment_target_not_owned")
    assert (response.status_code, response.json().get("detail")) == expected
    fixture.send.assert_not_called()


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("pane_id", "%8"), ("pid", "31338"), ("tmux_target", "other:0.0")])
async def test_attachment_paste_requires_matching_discovery(client, anonymous_client, bound_attachment, field, value):
    fixture = bound_attachment
    fixture.observed[0][field] = value
    response = await anonymous_client.post(fixture.url, headers={
        "X-Synth-City-Terminal-Token": await _token(client),
        "X-Synth-City-Session-Token": fixture.capability,
    }, json={"submit": True})
    assert (response.status_code, response.json().get("detail")) == (403, "attachment_target_not_owned")
    fixture.send.assert_not_called()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_mcp_attachment_paste_requires_ticket_and_same_origin(client, anonymous_client, bound_attachment):
    fixture = bound_attachment
    ticket = "X-Synth-City-Terminal-Token"
    capability = {"X-Synth-City-Session-Token": fixture.capability}
    other_target_ticket = await _token(client, target="other:0.0")
    valid_ticket = await _token(client)
    for extra, expected in (
        ({}, 401),
        ({ticket: other_target_ticket}, 401),
        ({ticket: valid_ticket, "Origin": "https://unrelated.example"}, 403),
        ({ticket: valid_ticket, "X-Synth-City-Session-Token": "synthetic-invalid-capability"}, 401),
    ):
        response = await anonymous_client.post(fixture.url, headers={**capability, **extra}, json={"submit": True})
        assert response.status_code == expected
    fixture.send.assert_not_called()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_attachment_endpoint_rejects_cross_origin(client):
    response = await client.get(
        "/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments",
        headers={
            "X-Synth-City-Terminal-Token": await _token(client),
            "Origin": "https://evil.example",
            "Host": "test",
        },
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_upload_rejects_unsupported_file(client):
    response = await client.post(
        "/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments",
        headers={"X-Synth-City-Terminal-Token": await _token(client)},
        files={"file": ("notes.txt", b"not an image", "text/plain")},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Unsupported image type"


@pytest.mark.asyncio
async def test_paste_attachment_sends_literal_text_then_delayed_enter(client, monkeypatch):
    upload = await client.post(
        "/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments",
        headers={"X-Synth-City-Terminal-Token": await _token(client)},
        files={"file": ("screen.png", PNG_BYTES, "image/png")},
    )
    attachment_id = upload.json()["id"]
    calls = []

    def fake_run(args, **_kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("app.services.agent_bridge.attachments.subprocess.run", fake_run)
    monkeypatch.setattr(
        "app.services.agent_bridge.attachments.time.sleep",
        lambda seconds: calls.append(["sleep", seconds]),
    )

    response = await client.post(
        f"/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments/{attachment_id}/paste",
        headers={"X-Synth-City-Terminal-Token": await _token(client)},
        json={"submit": True, "prefix": "Look: ", "suffix": "\nthanks"},
    )

    assert response.status_code == 200
    assert response.json()["submitted"] is True
    calls = [call for call in calls if call[1] != "capture-pane"]  # reads of the input box
    assert calls[0][:5] == ["tmux", "send-keys", "-t", "snazzyemail:0.0", "-l"]
    assert "\n" not in calls[0][5]
    assert calls[1][0] == "sleep"
    assert calls[2] == ["tmux", "send-keys", "-t", "snazzyemail:0.0", "Enter"]


@pytest.mark.asyncio
@pytest.mark.parametrize("before,typed_shows,submitted", [
    ("", True, True), ("a note of my own ", True, False), ("", False, False), ("! rm -r build ", True, False),
], ids=["empty box", "a person's text", "the text does not show", "a shell command"])
@pytest.mark.invariant
async def test_paste_attachment_presses_enter_only_on_its_own_text(client, monkeypatch, before, typed_shows, submitted):
    upload = await client.post(
        "/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments",
        headers={"X-Synth-City-Terminal-Token": await _token(client)},
        files={"file": ("screen.png", PNG_BYTES, "image/png")},
    )
    box, calls = [before], []

    def claude(args, **_kwargs):
        calls.append(args)
        if "-l" in args and typed_shows:
            box[0] += args[-1]
        rule = "─" * 400
        line = box[0] if box[0].startswith("!") else f"❯ {box[0]}"
        return SimpleNamespace(returncode=0, stdout=f"{rule}\n{line}\n{rule}\n", stderr="")

    monkeypatch.setattr("app.services.agent_bridge.attachments.subprocess.run", claude)
    monkeypatch.setattr("app.services.agent_bridge.attachments.time.sleep", lambda seconds: None)

    response = await client.post(
        f"/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments/{upload.json()['id']}/paste",
        headers={"X-Synth-City-Terminal-Token": await _token(client)},
        json={"submit": True},
    )

    assert response.json()["submitted"] is submitted and box[0].startswith(before)
    assert sum("-l" in call for call in calls) == 1  # the text is typed as asked
    assert sum(call[-1] == "Enter" for call in calls) == submitted


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_paste_attachment_can_require_interactive_relay(client, monkeypatch):
    upload = await client.post(
        "/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments",
        headers={"X-Synth-City-Terminal-Token": await _token(client)},
        files={"file": ("screen.png", PNG_BYTES, "image/png")},
    )
    attachment_id = upload.json()["id"]
    calls = []

    monkeypatch.setattr(
        "app.api.v1.agent_bridge.router.is_target_interactive",
        lambda _target: False,
    )
    monkeypatch.setattr(
        "app.services.agent_bridge.attachments.subprocess.run",
        lambda args, **_kwargs: calls.append(args),
    )

    response = await client.post(
        f"/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments/{attachment_id}/paste",
        headers={"X-Synth-City-Terminal-Token": await _token(client)},
        json={"submit": False, "require_interactive_relay": True},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "Terminal relay is read-only or not attached"
    assert calls == []


@pytest.mark.asyncio
async def test_delete_attachment_removes_file_and_row(client, db):
    upload = await client.post(
        "/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments",
        headers={"X-Synth-City-Terminal-Token": await _token(client)},
        files={"file": ("screen.png", PNG_BYTES, "image/png")},
    )
    attachment_id = upload.json()["id"]
    attachment = await db.get(BridgeSessionAttachment, attachment_id)
    assert attachment is not None
    storage_path = attachment.storage_path

    response = await client.delete(
        f"/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments/{attachment_id}",
        headers={"X-Synth-City-Terminal-Token": await _token(client)},
    )

    assert response.status_code == 200
    assert response.json()["deleted"] is True
    assert not Path(storage_path).exists()
    assert await db.get(BridgeSessionAttachment, attachment_id, populate_existing=True) is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_upload_and_delete_refuse_a_caller_without_a_ticket(client, gated, db):
    """Both routes check only the ticket. An admin gets one; the nearest caller who does not is the pane's Director."""
    target = "snazzyemail:0.0"
    base = f"/api/v1/agent-bridge/sessions/{target}/attachments"
    image = {"file": ("screen.png", PNG_BYTES, "image/png")}
    used = {"X-Synth-City-Terminal-Token": await _token(client)}
    attachment_id = (await client.post(base, headers=used, files=image)).json()["id"]
    team = AgentTeamPreset(name="Team of the pane")
    db.add(team)
    await db.flush()
    db.add(AgentPaneBinding(preset_id=team.id, pane_pid=31337, pane_proc_start="123", tmux_target=target))
    async with director(gated, db, team.id) as director_client:
        ticket = await director_client.get("/api/v1/agent-bridge/token", params={"target": target, "purpose": "attachment"})
        assert (ticket.status_code, ticket.json()["detail"]) == (403, {"code": "admin_required"})
        for method, url, body in (("POST", base, {"files": image}), ("DELETE", f"{base}/{attachment_id}", {})):
            other_target = {"X-Synth-City-Terminal-Token": await _token(client, target="other:0.0")}
            for caller, headers in ((director_client, {}), (client, {}), (client, used), (client, other_target)):
                refused = await caller.request(method, url, headers=headers, **body)
                assert (refused.status_code, refused.json()["detail"]) == (401, "Invalid or expired token")

    kept = (await db.scalars(select(BridgeSessionAttachment))).one()
    assert (kept.id, kept.target) == (attachment_id, target)
    files = [path for path in Path(settings.bridge_attachment_dir).rglob("*") if path.is_file()]
    assert files == [Path(kept.storage_path)] and files[0].read_bytes() == PNG_BYTES


@pytest.mark.asyncio
async def test_cleanup_expired_removes_file_and_row(db, tmp_path):
    storage_path = tmp_path / "attachments" / "expired.png"
    storage_path.parent.mkdir(parents=True, exist_ok=True)
    storage_path.write_bytes(PNG_BYTES)
    now = datetime.now(UTC).replace(tzinfo=None)
    attachment = BridgeSessionAttachment(
        target="snazzyemail:0.0",
        mime_type="image/png",
        size_bytes=len(PNG_BYTES),
        sha256="abc123",
        storage_path=str(storage_path),
        agent_path=str(storage_path),
        prompt_text=f"Please inspect this image: {storage_path}",
        created_at=now - timedelta(days=10),
        expires_at=now - timedelta(days=1),
    )
    db.add(attachment)
    await db.commit()
    await db.refresh(attachment)

    removed = await agent_bridge_attachment_service.cleanup_expired(db, now=now)

    assert removed == 1
    assert not storage_path.exists()
    assert await db.get(BridgeSessionAttachment, attachment.id) is None
