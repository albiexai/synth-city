"""Agent Bridge image attachment API tests."""
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models.database  # noqa: F401
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.database import BridgeSessionAttachment, MailAgentSession, MailTeamMember
from app.services.agent_bridge.attachments import agent_bridge_attachment_service
from app.services.agent_mail_service import agent_mail_service
from app.services import principal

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


@pytest_asyncio.fixture
async def client(db):
    async def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def attachment_boundaries(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "operator_token", "test-operator-secret")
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


async def _token(client, *, target="snazzyemail:0.0", headers=None) -> str:
    response = await client.get(
        "/api/v1/agent-bridge/token",
        params={"target": target, "purpose": "attachment"},
        headers=headers,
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
async def test_attachment_token_is_bound_to_target_and_cannot_paste_anonymously(client, monkeypatch):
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
    refused = await client.post(
        f"/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments/{upload.json()['id']}/paste",
        headers={"X-Synth-City-Terminal-Token": await _token(client)},
        json={"submit": False},
    )
    assert refused.status_code == 401
    assert calls == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_image_paste_refuses_a_member(client, monkeypatch):
    async def member_source(request, db):
        return principal.Principal(user_id=1, role="member", credential="emergency_key", via="api")

    monkeypatch.setattr(principal, "PRINCIPAL_SOURCES", [member_source])
    base = "/api/v1/agent-bridge/sessions/snazzyemail:0.0"
    token = {"X-Synth-City-Terminal-Token": await _token(client)}
    paste = await client.post(f"{base}/attachments/1/paste", json={"submit": False}, headers=token)
    assert (paste.status_code, paste.json()["detail"]["code"]) == (403, "admin_required")


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize(("bridge", "kill_handler"), [
    ("agent-bridge", "app.api.v1.agent_bridge.router.kill_session"),
    ("cc-bridge", "app.services.cc_bridge.spawn.kill_session"),
])
async def test_pane_deletion_checks_user_role(client, monkeypatch, bridge, kill_handler):
    role = "member"

    async def session_source(request, db):
        # A synthetic credential source exercises the role without an operator key.
        return principal.Principal(user_id=1, role=role, credential="test_session", via="api")  # type: ignore[arg-type]

    calls = []

    def kill_session(*, session_name, cleanup_worktree):
        calls.append((session_name, cleanup_worktree))
        return {"success": True}

    monkeypatch.setattr(principal, "PRINCIPAL_SOURCES", [session_source])
    monkeypatch.setattr(kill_handler, kill_session)
    path = f"/api/v1/{bridge}/sessions/synthetic:0.0"

    refused = await client.delete(path)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "admin_required")
    assert calls == []

    role = "admin"
    accepted = await client.delete(path, params={"cleanup_worktree": "true"})
    assert accepted.status_code == 200
    assert accepted.json() == {"success": True}
    assert calls == [("synthetic:0.0", True)]


@pytest_asyncio.fixture(params=[False, True], ids=["sign-in-off", "sign-in-on"])
async def bound_attachment(request, client, db, monkeypatch):
    monkeypatch.setattr(settings, "github_oauth_client_id", "synthetic-client" if request.param else "")
    monkeypatch.setattr(settings, "github_oauth_client_secret", "synthetic-secret")
    monkeypatch.setattr(settings, "synth_city_public_url", "http://test")
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    target_names = {"snazzyemail:0.0": "snazzyemail", "other:0.0": "other"}
    monkeypatch.setattr("app.services.agent_bridge.terminal_access._resolve_legacy_session", target_names.get)
    operator = {"X-Synth-City-Operator-Token": settings.operator_token}
    upload = await client.post(
        "/api/v1/agent-bridge/sessions/snazzyemail:0.0/attachments",
        headers={"X-Synth-City-Terminal-Token": await _token(client, headers=operator)},
        files={"file": ("screen.png", PNG_BYTES, "image/png")},
    )
    assert upload.status_code == 200
    capability = "synthetic-attachment-capability"
    member = MailTeamMember(identity_key="attachment-fixture", display_name="Attachment fixture",
                            repo_id="fixture", repo_path="/fixture", repo_name="fixture")
    db.add(member)
    await db.flush()
    session = MailAgentSession(
        member_id=member.id,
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
        session=session, observed=observed, send=send, capability=capability, operator=operator,
    )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_current_mcp_session_pastes_its_attachment_by_pane_id(client, bound_attachment):
    fixture = bound_attachment
    headers = {
        "X-Synth-City-Terminal-Token": await _token(client, headers=fixture.operator),
        "X-Synth-City-Session-Token": fixture.capability,
    }
    response = await client.post(fixture.url, headers=headers, json={"submit": True})
    assert response.status_code == 200
    assert response.json() == {"pasted": True, "submitted": True, "target": "snazzyemail:0.0"}
    fixture.send.assert_called_once()
    assert fixture.send.call_args.args[0] == "%7"
    assert fixture.send.call_args.kwargs == {"submit": True}

    assert (await client.post(fixture.url, headers=headers, json={"submit": True})).status_code == 401
    fixture.send.assert_called_once()


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("source", "hook"), ("tmux_target", "other:0.0"), ("pane_id", None),
    ("pid", 31338), ("bound_pane_pid", None), ("bound_pane_proc_start", None),
    ("bound_pane_proc_start", "124"),
])
async def test_attachment_paste_requires_current_mcp_ownership(client, db, bound_attachment, field, value):
    fixture = bound_attachment
    setattr(fixture.session, field, value)
    await db.commit()
    response = await client.post(fixture.url, headers={
        "X-Synth-City-Terminal-Token": await _token(client, headers=fixture.operator),
        "X-Synth-City-Session-Token": fixture.capability,
        **fixture.operator,
    }, json={"submit": True})
    assert (response.status_code, response.json().get("detail")) == (403, "attachment_target_not_owned")
    fixture.send.assert_not_called()


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("pane_id", "%8"), ("pid", "31338"), ("tmux_target", "other:0.0")])
async def test_attachment_paste_requires_matching_discovery(client, bound_attachment, field, value):
    fixture = bound_attachment
    fixture.observed[0][field] = value
    response = await client.post(fixture.url, headers={
        "X-Synth-City-Terminal-Token": await _token(client, headers=fixture.operator),
        "X-Synth-City-Session-Token": fixture.capability,
    }, json={"submit": True})
    assert (response.status_code, response.json().get("detail")) == (403, "attachment_target_not_owned")
    fixture.send.assert_not_called()


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("bound_attachment", [False], indirect=True)
async def test_offline_mcp_session_cannot_paste_with_optional_capabilities(client, db, bound_attachment, monkeypatch):
    fixture = bound_attachment
    monkeypatch.setattr(settings, "mail_capability_tokens_required", False)
    fixture.session.mailbox_status = "offline"
    await db.commit()
    response = await client.post(fixture.url, headers={
        "X-Synth-City-Terminal-Token": await _token(client, headers=fixture.operator),
        "X-Synth-City-Session-Token": fixture.capability,
    }, json={"submit": True})
    assert (response.status_code, response.json().get("detail")) == (403, "attachment_target_not_owned")
    fixture.send.assert_not_called()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_mcp_attachment_paste_requires_ticket_and_same_origin(client, bound_attachment):
    fixture = bound_attachment
    ticket = "X-Synth-City-Terminal-Token"
    capability = {"X-Synth-City-Session-Token": fixture.capability}
    other_target_ticket = await _token(client, target="other:0.0", headers=fixture.operator)
    valid_ticket = await _token(client, headers=fixture.operator)
    for extra, expected in (
        ({}, 401),
        ({ticket: other_target_ticket}, 401),
        ({ticket: valid_ticket, "Origin": "https://unrelated.example"}, 403),
        ({ticket: valid_ticket, "X-Synth-City-Session-Token": "synthetic-invalid-capability"}, 401),
    ):
        response = await client.post(fixture.url, headers={**capability, **extra}, json={"submit": True})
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
        headers={
            "X-Synth-City-Terminal-Token": await _token(client),
            "X-Synth-City-Operator-Token": "test-operator-secret",
        },
        json={"submit": True, "prefix": "Look: ", "suffix": "\nthanks"},
    )

    assert response.status_code == 200
    assert response.json()["submitted"] is True
    assert calls[0][:5] == ["tmux", "send-keys", "-t", "snazzyemail:0.0", "-l"]
    assert "\n" not in calls[0][5]
    assert calls[1][0] == "sleep"
    assert calls[2] == ["tmux", "send-keys", "-t", "snazzyemail:0.0", "Enter"]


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
        headers={
            "X-Synth-City-Terminal-Token": await _token(client),
            "X-Synth-City-Operator-Token": "test-operator-secret",
        },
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
    assert await db.get(BridgeSessionAttachment, attachment_id) is None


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
