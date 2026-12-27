"""Hook ingest endpoints: register, inject, heartbeat, fail soft."""
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.v1 import agent_mail
from app.models.database import (
    AgentPaneBinding, AgentTeamPreset, AgentTeamSlot, MailAgentSession, MailPaneLifecycle, MailTeamMember,
)
from app.models.schemas import MailMessageCreate
from app.services import opencode_version
from app.services.agent_mail_service import agent_mail_service
from app.utils import peer_process
from app.utils.peer_process import PeerPane
from tests.auth_clients import anonymous, gated_app
from tests.signin_required import required_signin as required_signin
from tests.users.test_user_sessions import signin_config as signin_config

pytestmark = pytest.mark.usefixtures("required_signin")


@pytest_asyncio.fixture
async def client(db):
    # The app makes its own sessions on the test's database. A hook carries no user credential.
    with gated_app(async_sessionmaker(db.bind, expire_on_commit=False)) as app:
        async with anonymous(app) as caller:
            yield caller


@pytest_asyncio.fixture
async def bound_hook_session(db, monkeypatch):
    preset = AgentTeamPreset(name="Hook fixture")
    db.add(preset)
    await db.flush()
    slot = AgentTeamSlot(
        preset_id=preset.id, position=0, display_name="Fixture slot", provider="claude-code",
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
        team_preset_id=preset.id, team_slot_id=slot.id, participant_kind="team_slot",
    )
    db.add(member)
    await db.commit()
    return MailAgentSession(
        member_id=member.id, source="mcp", session_key="mcp:verified-hook",
        provider=slot.provider, team_preset_id=preset.id, team_slot_id=slot.id,
        bound_pane_pid=pane.pane_pid, bound_pane_proc_start=pane.pane_proc_start,
    )


def _inbox_reminder(event):
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": "Check your Albiex Synth City inbox."}}


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize(("hook", "expected"), [
    ("session-start", _inbox_reminder("SessionStart")),
    ("user-prompt-submit", _inbox_reminder("UserPromptSubmit")),
    ("session-end", {}),
    ("input-wait", {}),
    ("pre-tool-use", {"guard": "unavailable"}),
    ("post-tool-use", {}),
])
async def test_signin_hook_fallback_without_open_session(client, db, signin_config, bound_hook_session, hook, expected):
    url = f"/api/v1/agent-mail/hooks/{hook}"
    payload = {"tool_name": "Edit", "team_slot_id": bound_hook_session.team_slot_id}
    response = await client.post(url, json=payload)
    assert (response.status_code, response.json()) == (200, expected)
    assert (await db.scalars(select(MailAgentSession))).all() == []

    bound_hook_session.closed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(bound_hook_session)
    await db.commit()
    response = await client.post(url, json=payload)
    assert (response.status_code, response.json()) == (200, expected)
    assert (await db.scalars(select(MailAgentSession))).all() == [bound_hook_session]
    assert bound_hook_session.closed_at is not None

    bound_hook_session.closed_at = None
    await db.commit()
    assert (await client.post(url, json=payload)).status_code == 200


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
@pytest.mark.parametrize("with_capability", [False, True], ids=["tokenless", "with-capability"])
async def test_signin_unbound_hooks_return_mail_free_fallbacks(
    client, db, signin_config, bound_hook_session, monkeypatch, with_capability,
):
    monkeypatch.setattr(agent_mail, "resolve_request_pane", lambda request: None)
    wake = AsyncMock()
    monkeypatch.setattr(agent_mail_service, "wake_members_with_results", wake)
    headers = {}
    expected_sessions = []
    if with_capability:
        db.add(bound_hook_session)
        await db.commit()
        token = await agent_mail_service.ensure_capability_token(db, bound_hook_session)
        assert token is not None
        headers["X-Synth-City-Session-Token"] = token
        expected_sessions.append(bound_hook_session)

        async def unexpected_capability_lookup(*args):
            pytest.fail("A native hook consulted capability auth without a verified pane")

        monkeypatch.setattr(agent_mail, "mail_session", unexpected_capability_lookup)

    payload = {"session_id": "unbound-fixture", "cwd": "/fixture", "tool_name": "Edit", "team_slot_id": 1}
    for hook, expected in (
        ("session-start", _inbox_reminder("SessionStart")),
        ("user-prompt-submit", _inbox_reminder("UserPromptSubmit")),
        ("pre-tool-use", {"guard": "unavailable"}),
        ("session-end", {}),
        ("input-wait", {}),
        ("post-tool-use", {}),
    ):
        response = await client.post(f"/api/v1/agent-mail/hooks/{hook}", json=payload, headers=headers)
        assert (response.status_code, response.json()) == (200, expected)
    assert (await db.scalars(select(MailAgentSession))).all() == expected_sessions
    assert (await db.scalars(select(MailTeamMember.id))).all() == [bound_hook_session.member_id]
    wake.assert_not_awaited()


def _hook_row(mcp, key, **values):
    return MailAgentSession(**{
        "member_id": mcp.member_id, "provider": mcp.provider, "source": "hook", "session_key": key,
        "team_preset_id": mcp.team_preset_id, "team_slot_id": mcp.team_slot_id,
        "bound_pane_pid": mcp.bound_pane_pid, "bound_pane_proc_start": mcp.bound_pane_proc_start,
        **values,
    })


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("qualify", [False, True])
async def test_signin_session_end_keeps_mcp_session_available(
    client, db, signin_config, bound_hook_session, monkeypatch, qualify,
):
    mcp = bound_hook_session
    mcp.capability_token_hash = "synthetic-capability-hash"
    mcp.wake_enabled = True
    mcp.pid = mcp.bound_pane_pid
    key = f"cc:clear-fixture:team-slot:{mcp.team_slot_id}" if qualify else "cc:clear-fixture"
    hook = _hook_row(mcp, key)
    other = _hook_row(mcp, "cc:another-hook-fixture")
    observed = _hook_row(
        mcp, "observed:fixture", source="observed", mailbox_status="observed",
        pid=mcp.bound_pane_pid, pane_id="fixture-pane", tmux_target="fixture:0.0",
    )
    db.add_all([hook, other, observed])
    await db.flush()
    db.add(mcp)
    await db.commit()
    monkeypatch.setattr(peer_process, "pane_is_alive", lambda pid, start: (pid, start) == (mcp.pid, "1700"))

    response = await client.post("/api/v1/agent-mail/hooks/session-end", json={"session_id": "clear-fixture"})

    assert (response.status_code, response.json()) == (200, {})
    for row in (mcp, hook, other):
        await db.refresh(row)
    assert (mcp.mailbox_status, mcp.wake_enabled, mcp.capability_token_hash, mcp.closed_at) == (
        "connected", True, "synthetic-capability-hash", None,
    )
    assert hook.mailbox_status == "offline"
    assert other.mailbox_status == "connected"
    target = await agent_mail_service._nudge_session_for_member(
        db, mcp.member_id, datetime.now(timezone.utc).replace(tzinfo=None),
    )
    assert target.id == observed.id


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("existing_mcp", [False, True])
async def test_signin_post_tool_use_registers_bound_hook_activity(client, db, signin_config, bound_hook_session, existing_mcp):
    mcp = bound_hook_session
    if existing_mcp:
        mcp.wake_enabled = True
        db.add(mcp)
        await db.commit()
    url = "/api/v1/agent-mail/hooks/post-tool-use"
    payload = {"session_id": "activity-fixture", "cwd": "/fixture", "tool_input": {"file_path": "/fixture/first.py"}}
    response = await client.post(url, json=payload)
    assert (response.status_code, response.json()) == (200, {})
    hook = await db.scalar(select(MailAgentSession).where(MailAgentSession.source == "hook"))
    assert hook is not None
    assert hook.session_key == f"cc:activity-fixture:team-slot:{mcp.team_slot_id}"
    assert (hook.team_preset_id, hook.team_slot_id) == (mcp.team_preset_id, mcp.team_slot_id)
    assert (hook.bound_pane_pid, hook.bound_pane_proc_start) == (mcp.bound_pane_pid, mcp.bound_pane_proc_start)
    assert hook.pid == mcp.bound_pane_pid
    assert (hook.activity, hook.capability_token_hash, hook.wake_enabled) == ("edited first.py", None, False)
    if existing_mcp:
        await db.refresh(mcp)
        assert (mcp.mailbox_status, mcp.wake_enabled, mcp.activity) == ("connected", True, "edited first.py")
    else:
        start = await client.post("/api/v1/agent-mail/hooks/session-start", json=payload)
        assert (start.status_code, start.json()) == (200, _inbox_reminder("SessionStart"))

    payload["tool_input"]["file_path"] = "/fixture/second.py"
    assert (await client.post(url, json=payload)).status_code == 200
    await db.refresh(hook)
    assert hook.activity == "edited second.py"


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("override", [
    {"source": "observed"}, {"capability_token_hash": "synthetic-hook-capability"},
    {"closed_at": datetime(2026, 1, 1)}, {"provider": "codex-cli"},
    {"team_preset_id": None}, {"team_slot_id": None},
    {"bound_pane_pid": 1500}, {"bound_pane_proc_start": "1800"},
])
async def test_signin_hook_session_updates_require_own_open_hook_row(
    client, db, signin_config, bound_hook_session, override,
):
    mcp = bound_hook_session
    row = _hook_row(mcp, f"cc:existing-fixture:team-slot:{mcp.team_slot_id}", **override)
    db.add(row)
    await db.commit()
    before = (row.mailbox_status, row.last_seen_at, row.activity)
    payload = {"session_id": "existing-fixture", "tool_input": {"file_path": "/fixture/record.py"}}
    for event in ("session-end", "post-tool-use"):
        response = await client.post(f"/api/v1/agent-mail/hooks/{event}", json=payload)
        assert (response.status_code, response.json()) == (200, {})
        await db.refresh(row)
        assert (row.mailbox_status, row.last_seen_at, row.activity) == before
    assert (await db.scalars(select(MailAgentSession))).all() == [row]
    assert len((await db.scalars(select(MailTeamMember))).all()) == 1


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("inactive", ["retired", "disabled_slot", "old_pane", "other_preset"])
async def test_signin_inactive_pane_hooks_keep_only_the_reminder(
    client, db, signin_config, bound_hook_session, inactive,
):
    mcp = bound_hook_session
    db.add(mcp)
    if inactive == "retired":
        db.add(MailPaneLifecycle(
            pane_pid=mcp.bound_pane_pid, pane_proc_start=mcp.bound_pane_proc_start,
            retired_at=datetime.now(timezone.utc).replace(tzinfo=None),
        ))
    elif inactive == "disabled_slot":
        slot = await db.get(AgentTeamSlot, mcp.team_slot_id)
        slot.enabled = False
    else:
        binding = await db.scalar(select(AgentPaneBinding))
        if inactive == "old_pane":
            binding.pane_proc_start = "1800"
        else:
            preset = AgentTeamPreset(name="Separate fixture")
            db.add(preset)
            await db.flush()
            binding.preset_id = preset.id
    await db.commit()

    response = await client.post("/api/v1/agent-mail/hooks/session-start", json={})

    assert (response.status_code, response.json()) == (200, _inbox_reminder("SessionStart"))
    response = await client.post("/api/v1/agent-mail/hooks/post-tool-use", json={"session_id": "inactive-fixture"})
    assert (response.status_code, response.json()) == (200, {})
    assert (await db.scalars(select(MailAgentSession))).all() == [mcp]


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_native_hook_write_rechecks_slot_binding(db, bound_hook_session):
    mcp = bound_hook_session
    pane = PeerPane(mcp.bound_pane_pid, mcp.bound_pane_proc_start, "fixture:0.0", 1401)
    slot = await agent_mail_service.native_hook_slot(db, pane)
    assert slot is not None
    named = f"cc:observed-fixture:team-slot:{slot.id}"
    row = _hook_row(mcp, named)
    db.add(row)
    binding = await db.scalar(select(AgentPaneBinding))
    binding.pane_proc_start = "1900"
    await db.commit()

    await agent_mail_service.update_native_hook_session(db, pane, slot, named, "cc:observed-fixture", ended=True)
    await agent_mail_service.update_native_hook_session(
        db, pane, slot, f"cc:new-fixture:team-slot:{slot.id}", "cc:new-fixture", ended=False,
    )

    await db.refresh(row)
    assert row.mailbox_status == "connected"
    assert (await db.scalars(select(MailAgentSession))).all() == [row]


def _opencode_gate(monkeypatch, state, pane=None):
    from types import SimpleNamespace

    seen = []
    monkeypatch.setattr(
        "app.api.v1.agent_mail.resolve_request_pane_detailed",
        lambda _request: SimpleNamespace(pane=pane, walked_pids=(41, 40)),
    )

    def gate(pane, walked):
        seen.append(tuple(walked))
        return opencode_version.VersionGate(state, "2.0.29" if state == "ok" else None, None if state == "ok" else "fixture")

    monkeypatch.setattr(opencode_version, "member_gate_for_peer", gate)
    return seen


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("state", ["unsupported", "unknown", "ok"])
async def test_signin_opencode_native_registration_checks_peer(
    client, db, signin_config, bound_hook_session, monkeypatch, state,
):
    mcp = bound_hook_session
    slot = await db.get(AgentTeamSlot, mcp.team_slot_id)
    slot.provider = "opencode-cli"
    await db.commit()
    pane = PeerPane(mcp.bound_pane_pid, mcp.bound_pane_proc_start, "fixture:0.0", 1401)
    seen = _opencode_gate(monkeypatch, state, pane)
    response = await client.post("/api/v1/agent-mail/hooks/post-tool-use", json={
        "provider": "opencode-cli", "session_id": "peer-fixture",
    })
    assert (response.status_code, response.json()) == (200, {})
    assert seen == [(41, 40)]
    hook = await db.scalar(select(MailAgentSession))
    if state == "ok":
        assert hook.session_key == f"opencode:peer-fixture:team-slot:{slot.id}"
    else:
        assert hook is None


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize(("provider", "prefix"), [("codex-cli", "codex"), ("copilot-cli", "copilot")])
async def test_signin_native_hook_session_key_names_the_provider(
    client, db, signin_config, bound_hook_session, monkeypatch, provider, prefix,
):
    slot = await db.get(AgentTeamSlot, bound_hook_session.team_slot_id)
    slot.provider = provider
    await db.commit()
    monkeypatch.setattr(opencode_version, "member_gate_for_peer",
                        lambda *_: pytest.fail("the OpenCode gate ran for another provider"))
    response = await client.post("/api/v1/agent-mail/hooks/post-tool-use", json={
        "provider": provider, "session_id": "peer-fixture",
    })
    assert (response.status_code, response.json()) == (200, {})
    hook = await db.scalar(select(MailAgentSession))
    assert (hook.provider, hook.session_key) == (provider, f"{prefix}:peer-fixture:team-slot:{slot.id}")


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_signin_native_hook_registration_uses_bound_provider(client, db, signin_config, bound_hook_session):
    response = await client.post("/api/v1/agent-mail/hooks/post-tool-use", json={
        "provider": "codex-cli", "session_id": "provider-fixture",
    })
    assert (response.status_code, response.json()) == (200, {})
    assert (await db.scalars(select(MailAgentSession))).all() == []


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_session_start_without_session_id_fails_soft(client):
    resp = await client.post("/api/v1/agent-mail/hooks/session-start", json={"cwd": "/tmp"})
    assert resp.status_code == 200
    assert resp.json()["hookSpecificOutput"]["additionalContext"] == "Check your Albiex Synth City inbox."


@pytest.mark.asyncio
async def test_user_prompt_submit_injects_only_when_inbox_nonempty(client, db, bound_hook_session):
    other = MailTeamMember(
        identity_key="repo:other", repo_id="other", repo_path="/tmp/o", repo_name="o", display_name="o",
        team_preset_id=bound_hook_session.team_preset_id,
    )
    db.add_all([bound_hook_session, other])
    await db.commit()
    url = "/api/v1/agent-mail/hooks/user-prompt-submit"
    resp = await client.post(url, json={"session_id": "s1", "prompt": "hi"})
    assert resp.json() == {}

    await agent_mail_service.send_message(db, MailMessageCreate(
        sender_member_id=other.id, recipient_member_id=bound_hook_session.member_id, body_markdown="ping"))

    resp = await client.post(url, json={"session_id": "s1", "prompt": "hi"})
    out = resp.json()["hookSpecificOutput"]
    assert out["hookEventName"] == "UserPromptSubmit"
    assert "1 unread" in out["additionalContext"]
