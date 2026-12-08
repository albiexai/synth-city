"""Hook ingest endpoints: register, inject, heartbeat, fail soft."""
from datetime import datetime, timezone

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.database import get_db
from app.main import app
from app.api.v1 import agent_mail
from app.models.database import AgentPaneBinding, AgentTeamPreset, AgentTeamSlot, MailAgentSession, MailTeamMember
from app.models.schemas import MailMessageCreate
from app.services.agent_mail_service import agent_mail_service
from app.utils.repo_utils import derive_repo_identity
from app.utils.peer_process import PeerPane
from tests.users.test_user_sessions import signin_config as signin_config


@pytest_asyncio.fixture
async def client(db):
    async def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


async def _authenticated_headers(client, cwd):
    response = await client.post("/api/v1/agent-mail/agent/register", json={
        "source": "mcp", "provider": "claude-code", "session_key": "mcp:s1", "cwd": str(cwd)})
    assert response.status_code == 200
    return {"X-Synth-City-Session-Token": response.json()["capability_token"]}


@pytest_asyncio.fixture
async def bound_hook_session(db, monkeypatch):
    preset = AgentTeamPreset(name="Hook fixture")
    db.add(preset)
    await db.flush()
    slot = AgentTeamSlot(
        preset_id=preset.id, position=0, display_name="Fixture slot", provider="codex-cli",
        repo_id="fixture", repo_path="/fixture", repo_name="fixture",
    )
    db.add(slot)
    await db.flush()
    pane = PeerPane(pane_pid=1400, pane_proc_start="1700", tmux_target="fixture:0.0", peer_pid=1401)
    db.add(AgentPaneBinding(
        pane_pid=pane.pane_pid, pane_proc_start=pane.pane_proc_start, slot_id=slot.id, preset_id=preset.id,
    ))
    monkeypatch.setattr(agent_mail, "resolve_request_pane", lambda request: pane)

    member = MailTeamMember(
        identity_key="verified-hook-member", display_name="Hook member",
        repo_id="fixture", repo_path="/fixture", repo_name="fixture",
        team_preset_id=preset.id, team_slot_id=slot.id,
    )
    db.add(member)
    await db.commit()
    return MailAgentSession(
        member_id=member.id, source="mcp", session_key="mcp:verified-hook",
        provider=slot.provider, team_preset_id=preset.id, team_slot_id=slot.id,
        bound_pane_pid=pane.pane_pid, bound_pane_proc_start=pane.pane_proc_start,
    )


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("hook", [
    "session-start", "user-prompt-submit", "session-end",
    "input-wait", "pre-tool-use", "post-tool-use",
])
async def test_hook_requires_bound_open_session_with_signin_on(client, db, signin_config, bound_hook_session, hook):
    url = f"/api/v1/agent-mail/hooks/{hook}"
    assert (await client.post(url, json={})).status_code == 401

    bound_hook_session.closed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(bound_hook_session)
    await db.commit()
    response = await client.post(url, json={})
    assert (response.status_code, response.json()["detail"]) == (401, "session_token_required")

    bound_hook_session.closed_at = None
    await db.commit()
    response = await client.post(url, json={})
    assert response.status_code == 200


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_signin_session_start_shows_only_verified_team(client, db, signin_config, bound_hook_session):
    other_team = AgentTeamPreset(name="Separate roster fixture")
    db.add(other_team)
    await db.flush()
    db.add_all([
        bound_hook_session,
        MailTeamMember(
            identity_key="same-team-roster-fixture", display_name="Same team fixture",
            repo_id="fixture", repo_path="/fixture", repo_name="fixture",
            team_preset_id=bound_hook_session.team_preset_id,
        ),
        MailTeamMember(
            identity_key="other-team-roster-fixture", display_name="Other team fixture",
            repo_id="other-fixture", repo_path="/other-fixture", repo_name="other-fixture",
            team_preset_id=other_team.id,
        ),
    ])
    await db.commit()

    response = await client.post("/api/v1/agent-mail/hooks/session-start", json={})

    assert response.status_code == 200
    context = response.json()["hookSpecificOutput"]["additionalContext"]
    assert 'You are "Hook member"' in context
    assert "Same team fixture (fixture, offline)" in context
    assert "Other team fixture" not in context
    assert "other-fixture" not in context


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_hook_from_unbound_process_refused(client, signin_config, monkeypatch):
    monkeypatch.setattr(agent_mail, "resolve_request_pane", lambda request: None)
    response = await client.post("/api/v1/agent-mail/hooks/session-start", json={})
    assert response.status_code == 401


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_session_start_uses_authenticated_member_and_injects(client, db, tmp_path):
    cwd = tmp_path / "myrepo"
    cwd.mkdir()
    headers = await _authenticated_headers(client, cwd)
    resp = await client.post(
        "/api/v1/agent-mail/hooks/session-start",
        headers=headers,
        json={"session_id": "s1", "cwd": str(cwd), "source": "startup"},
    )
    assert resp.status_code == 200
    out = resp.json()["hookSpecificOutput"]
    assert out["hookEventName"] == "SessionStart"
    assert 'You are "myrepo"' in out["additionalContext"]

    team = await agent_mail_service.list_team(db)
    assert team[0].status == "connected"


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_codex_hook_registers_with_codex_session_key(client, db, tmp_path):
    cwd = tmp_path / "myrepo"
    cwd.mkdir()

    resp = await client.post(
        "/api/v1/agent-mail/hooks/post-tool-use",
        json={
            "provider": "codex-cli",
            "session_id": "codex-session",
            "cwd": str(cwd),
            "pid": 123,
        },
    )

    assert resp.status_code == 200
    team = await agent_mail_service.list_team(db)
    assert team[0].sessions[0].provider == "codex-cli"
    assert team[0].sessions[0].session_key == "codex:codex-session"


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_copilot_hook_registers_with_copilot_session_key(client, db, tmp_path):
    cwd = tmp_path / "myrepo"
    cwd.mkdir()

    resp = await client.post(
        "/api/v1/agent-mail/hooks/post-tool-use",
        json={
            "provider": "copilot-cli",
            "session_id": "copilot-session",
            "cwd": str(cwd),
            "pid": 123,
        },
    )

    assert resp.status_code == 200
    team = await agent_mail_service.list_team(db)
    assert team[0].sessions[0].provider == "copilot-cli"
    assert team[0].sessions[0].session_key == "copilot:copilot-session"


def _opencode_gate(monkeypatch, state):
    from types import SimpleNamespace

    from app.services import opencode_version

    seen = []
    monkeypatch.setattr(
        "app.api.v1.agent_mail.resolve_request_pane_detailed",
        lambda _request: SimpleNamespace(pane=None, walked_pids=(41, 40)),
    )

    def gate(pane, walked):
        seen.append(tuple(walked))
        return opencode_version.VersionGate(state, "2.0.29" if state == "ok" else None, None if state == "ok" else "fixture")

    monkeypatch.setattr(opencode_version, "member_gate_for_peer", gate)
    return seen


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_opencode_hook_registers_with_opencode_session_key(client, db, tmp_path, monkeypatch):
    cwd = tmp_path / "myrepo"
    cwd.mkdir()
    seen = _opencode_gate(monkeypatch, "ok")

    resp = await client.post(
        "/api/v1/agent-mail/hooks/post-tool-use",
        json={
            "provider": "opencode-cli",
            "session_id": "opencode-session",
            "cwd": str(cwd),
            "pid": 123,
        },
    )

    assert resp.status_code == 200
    team = await agent_mail_service.list_team(db)
    assert team[0].sessions[0].provider == "opencode-cli"
    assert team[0].sessions[0].session_key == "opencode:opencode-session"
    assert seen == [(41, 40)]  # the kernel-derived chain, not the claimed pid


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["unsupported", "unknown", "ok"])
@pytest.mark.parametrize("route", ["session-start", "user-prompt-submit", "post-tool-use"])
@pytest.mark.invariant
async def test_opencode_hook_registration_is_refused_below_2(client, db, tmp_path, monkeypatch, state, route):
    from app.config import settings

    # Test-only: without capability tokens every hook route reaches the version
    # gate instead of stopping at authentication first.
    monkeypatch.setattr(settings, "mail_capability_tokens_required", False)
    cwd = tmp_path / "myrepo"
    cwd.mkdir()
    seen = _opencode_gate(monkeypatch, state)

    resp = await client.post(
        f"/api/v1/agent-mail/hooks/{route}",
        json={"provider": "opencode-cli", "session_id": "opencode-v1", "cwd": str(cwd), "pid": 123},
    )

    assert resp.status_code == 200
    assert seen == [(41, 40)]  # the gate was reached, on the kernel-derived chain
    sessions = (await db.execute(select(MailAgentSession))).scalars().all()
    if state == "ok":
        assert [session.provider for session in sessions] == ["opencode-cli"]
    else:
        assert sessions == []


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_hook_gate_applies_only_to_opencode(client, db, tmp_path, monkeypatch):
    from app.services import opencode_version

    cwd = tmp_path / "myrepo"
    cwd.mkdir()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("the OpenCode gate ran for another provider")

    monkeypatch.setattr(opencode_version, "member_gate_for_peer", forbidden)
    resp = await client.post(
        "/api/v1/agent-mail/hooks/post-tool-use",
        json={"provider": "copilot-cli", "session_id": "copilot-other", "cwd": str(cwd), "pid": 123},
    )
    assert resp.status_code == 200
    assert len((await db.execute(select(MailAgentSession))).scalars().all()) == 1


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_codex_hook_session_key_is_team_slot_qualified(client, db, tmp_path):
    cwd = tmp_path / "myrepo"
    cwd.mkdir()
    ident = derive_repo_identity(str(cwd))
    preset = AgentTeamPreset(name="Same repo team")
    db.add(preset)
    await db.flush()
    planner = AgentTeamSlot(
        preset_id=preset.id,
        position=0,
        display_name="Planner",
        provider="codex-cli",
        repo_id=ident["repo_id"],
        repo_path=ident["repo_root"],
        repo_name=ident["repo_name"],
    )
    implementer = AgentTeamSlot(
        preset_id=preset.id,
        position=1,
        display_name="Implementer",
        provider="codex-cli",
        repo_id=ident["repo_id"],
        repo_path=ident["repo_root"],
        repo_name=ident["repo_name"],
    )
    db.add_all([planner, implementer])
    await db.commit()
    await db.refresh(preset)
    await db.refresh(planner)
    await db.refresh(implementer)

    for slot in (planner, implementer):
        resp = await client.post(
            "/api/v1/agent-mail/hooks/post-tool-use",
            json={
                "provider": "codex-cli",
                "session_id": "shared-resumed-session",
                "cwd": str(cwd),
                "pid": 123,
                "team_preset_id": preset.id,
                "team_slot_id": slot.id,
            },
        )
        assert resp.status_code == 200

    sessions = (
        await db.execute(
            select(MailAgentSession).order_by(MailAgentSession.session_key.asc())
        )
    ).scalars().all()
    assert {session.session_key for session in sessions} == {
        f"codex:shared-resumed-session:team-slot:{planner.id}",
        f"codex:shared-resumed-session:team-slot:{implementer.id}",
    }
    assert {session.team_slot_id for session in sessions} == {planner.id, implementer.id}


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_session_start_without_session_id_fails_soft(client):
    resp = await client.post("/api/v1/agent-mail/hooks/session-start", json={"cwd": "/tmp"})
    assert resp.status_code == 200
    assert resp.json()["hookSpecificOutput"]["additionalContext"] == "Check your Albiex Synth City inbox."


@pytest.mark.asyncio
async def test_user_prompt_submit_injects_only_when_inbox_nonempty(client, db, tmp_path):
    cwd_path = tmp_path / "myrepo"
    cwd_path.mkdir()
    cwd = str(cwd_path)
    headers = await _authenticated_headers(client, cwd)
    await client.post(
        "/api/v1/agent-mail/hooks/session-start",
        headers=headers,
        json={"session_id": "s1", "cwd": cwd},
    )
    resp = await client.post(
        "/api/v1/agent-mail/hooks/user-prompt-submit",
        headers=headers,
        json={"session_id": "s1", "cwd": cwd, "prompt": "hi"},
    )
    assert resp.json() == {}

    team = await agent_mail_service.list_team(db)
    me = team[0]
    other = MailTeamMember(
        identity_key="repo:other",
        repo_id="other",
        repo_path="/tmp/o",
        repo_name="o",
        display_name="o",
    )
    db.add(other)
    await db.commit()
    await db.refresh(other)
    await agent_mail_service.send_message(
        db,
        MailMessageCreate(sender_member_id=other.id, recipient_member_id=me.id, body_markdown="ping"),
    )

    resp = await client.post(
        "/api/v1/agent-mail/hooks/user-prompt-submit",
        headers=headers,
        json={"session_id": "s1", "cwd": cwd, "prompt": "hi"},
    )
    out = resp.json()["hookSpecificOutput"]
    assert out["hookEventName"] == "UserPromptSubmit"
    assert "1 unread" in out["additionalContext"]


@pytest.mark.asyncio
async def test_session_end_marks_offline(client, db, tmp_path):
    cwd_path = tmp_path / "myrepo"
    cwd_path.mkdir()
    cwd = str(cwd_path)
    await client.post(
        "/api/v1/agent-mail/hooks/post-tool-use",
        json={"session_id": "s1", "cwd": cwd},
    )
    resp = await client.post(
        "/api/v1/agent-mail/hooks/session-end",
        json={"session_id": "s1", "cwd": cwd},
    )
    assert resp.status_code == 200
    team = await agent_mail_service.list_team(db)
    assert team[0].status == "offline"


@pytest.mark.asyncio
async def test_post_tool_use_updates_activity(client, db, tmp_path):
    cwd_path = tmp_path / "myrepo"
    cwd_path.mkdir()
    cwd = str(cwd_path)
    await client.post(
        "/api/v1/agent-mail/hooks/post-tool-use",
        json={"session_id": "s1", "cwd": cwd},
    )
    resp = await client.post(
        "/api/v1/agent-mail/hooks/post-tool-use",
        json={
            "session_id": "s1",
            "cwd": cwd,
            "tool_name": "Edit",
            "tool_input": {"file_path": f"{cwd}/src/main.py"},
        },
    )
    assert resp.status_code == 200
    team = await agent_mail_service.list_team(db)
    assert "main.py" in team[0].sessions[0].activity
