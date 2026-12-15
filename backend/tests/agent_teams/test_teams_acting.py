"""Owned Supervisor authority at the service and API boundaries, using fixture data."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.database import (
    AgentTeamPreset, CampaignPaceRequest, CampaignSnapshot, FactoryUser, GithubWorkItem, MailAgentSession,
    MailExternalActor, MailMessage, MailReceipt, MailTeamMember, TeamDirector, TeamGithubScope,
)
from app.services import campaign_pace_service as pace
from app.services import campaign_snapshot_service as snapshots
from app.services import github_issue_difficulty_service as difficulty
from app.services import github_leader_recovery_service as recovery
from app.services import supervisor_ownership
from app.services.agent_mail_service import agent_mail_service
from tests.agent_teams.test_agent_team_supervisor import make_actor
from tests.agent_teams.test_campaign_pace_summary import NOW, _payload, _submission
from tests.agent_teams.test_campaign_pace_summary import db as db
from tests.agent_teams.test_campaign_pace_summary import fresh_cache as fresh_cache
from tests.agent_teams.test_campaign_pace_summary import team as team
from tests.agent_teams.test_campaign_pace_summary import world as world
from tests.users.test_read_authority import read_client as read_client
from tests.users.test_user_sessions import issue_session
from tests.users.test_user_sessions import signin_config as signin_config
from tests.users.test_users_api import OPERATOR, seed_directed_team
from tests.users.test_users_api import user_store as user_store

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

EXTERNAL = "/api/v1/external/agent-mail"
PRESETS = "/api/v1/agent-teams/presets"
ACTOR_KEY = "owned-actor-fixture"
ACTOR_HEADERS = {"Authorization": f"Bearer {ACTOR_KEY}"}


@pytest_asyncio.fixture
async def scoped_actor(read_client, user_store, monkeypatch):
    monkeypatch.setattr(agent_mail_service, "sync_observed_sessions", AsyncMock())
    owner, _, _ = await issue_session(user_store, "actor-owner")
    other, _, _ = await issue_session(user_store, "other-director")
    async with user_store() as db:
        actor_id = await make_actor(db, ACTOR_KEY)
    async with user_store.begin() as db:
        allowed = await seed_directed_team(db, "Directed team", owner)
        denied = await seed_directed_team(db, "Other team", other)
        (await db.get(MailExternalActor, actor_id)).owner_user_id = owner
    cases = []
    for preset_id in (allowed, denied):
        bound = await read_client.put(f"{PRESETS}/{preset_id}/supervisor", headers=OPERATOR,
                                      json={"actor_id": actor_id})
        assert bound.status_code == 200
        async with user_store.begin() as db:
            member = MailTeamMember(identity_key=f"fixture-{preset_id}", display_name="Recipient", repo_id="fixture",
                                    repo_path="/fixture", repo_name="fixture", team_preset_id=preset_id)
            db.add(member)
            await db.flush()
            sent = MailMessage(kind="context_request", sender_actor_id=actor_id, sender_type="external_actor",
                               recipient_member_id=member.id, audience_type="member", audience_id=str(member.id),
                               body_markdown="Fixture request", request_status="answered")
            notice = MailMessage(kind="message", sender_member_id=member.id, sender_type="member",
                                 audience_type="team_preset", audience_id=str(preset_id),
                                 payload={"supervisor_actor_id": actor_id}, body_markdown="Fixture notice")
            db.add_all([sent, notice])
            await db.flush()
            db.add(MailReceipt(message_id=sent.id, member_id=member.id))
            cases.append(SimpleNamespace(preset=preset_id, member=member.id, sent=sent.id, notice=notice.id))
    return SimpleNamespace(id=actor_id, owner=owner, directed=cases[0], undirected=cases[1])


async def test_team_scope_filters_roster_inbox_and_shim_reads(read_client, scoped_actor):
    allowed, denied = scoped_actor.directed, scoped_actor.undirected
    roster = await read_client.get(f"{EXTERNAL}/members", headers=ACTOR_HEADERS)
    assert roster.status_code == 200
    assert {row["id"] for row in roster.json()["members"]} == {allowed.member}
    inbox = await read_client.get(f"{EXTERNAL}/supervisor-inbox", headers=ACTOR_HEADERS)
    assert inbox.status_code == 200
    assert {row["id"] for row in inbox.json()} == {allowed.notice}
    for target, status in ((allowed, 200), (denied, 403)):
        summary = await read_client.get(f"{PRESETS}/{target.preset}/summary", headers=ACTOR_HEADERS)
        assert summary.status_code == status


@pytest.mark.parametrize("mode", ("directed", "undirected", "unowned"))
async def test_owned_scope_for_send_checkin_and_request_actions(read_client, user_store, scoped_actor, mode):
    target = scoped_actor.directed if mode == "directed" else scoped_actor.undirected
    allowed = mode != "undirected"
    if mode == "unowned":
        async with user_store.begin() as db:
            (await db.get(MailExternalActor, scoped_actor.id)).owner_user_id = None
    paths = (f"/threads/{target.sent}", f"/threads/{target.notice}",
             f"/requests/{target.sent}/status", f"/requests/{target.sent}/wait?timeout_seconds=0")
    for path in paths:
        response = await read_client.get(EXTERNAL + path, headers=ACTOR_HEADERS)
        assert response.status_code == (200 if allowed else 403), path
    send = await read_client.post(f"{EXTERNAL}/messages", headers=ACTOR_HEADERS, json={
        "recipient_member_id": target.member, "body_markdown": "Fixture message",
    })
    assert send.status_code == (200 if allowed else 403)
    next_check = datetime.now(timezone.utc) + timedelta(minutes=5)
    checkin = await read_client.post(f"{EXTERNAL}/supervisor-checkin", headers=ACTOR_HEADERS, json={
        "preset_id": target.preset, "next_check_at": next_check.isoformat(),
    })
    assert checkin.status_code == (200 if allowed else 403)
    for path, refusal in (("actor-ack", 403), ("ack", 400)):
        async with user_store.begin() as db:
            (await db.get(MailMessage, target.sent)).request_status = "answered"
        response = await read_client.post(f"{EXTERNAL}/requests/{target.sent}/{path}", headers=ACTOR_HEADERS)
        assert response.status_code == (200 if allowed else refusal), path
        async with user_store() as db:
            root = await db.get(MailMessage, target.sent)
            assert root.request_status == ("acknowledged" if allowed else "answered")
    if not allowed:
        async with user_store.begin() as db:
            (await db.get(MailMessage, target.sent)).request_status = "pending"
        response = await read_client.post(f"{EXTERNAL}/requests/{target.sent}/ack", headers=ACTOR_HEADERS)
        assert response.status_code == 400


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Owned actor sends require the bound-and-directed scope.")
async def test_scope_guard_removal(read_client, scoped_actor, monkeypatch):
    skipped = AsyncMock(return_value=None)
    monkeypatch.setattr(supervisor_ownership, "teams_acting", skipped)
    response = await read_client.post(f"{EXTERNAL}/messages", headers=ACTOR_HEADERS, json={
        "recipient_member_id": scoped_actor.undirected.member, "body_markdown": "Fixture message",
    })
    if not skipped.await_count or response.status_code != 200:
        pytest.fail("The substituted scope guard did not admit the fixture send.")
    assert response.status_code == 403


async def test_owned_request_wait_can_poll_pending_status(read_client, user_store, scoped_actor):
    root_id = scoped_actor.directed.sent
    async with user_store.begin() as db:
        (await db.get(MailMessage, root_id)).request_status = "pending"
    response = await read_client.get(f"{EXTERNAL}/requests/{root_id}/wait?timeout_seconds=1", headers=ACTOR_HEADERS)
    assert response.status_code == 200
    assert response.json()["request_status"] == "pending"


@pytest.mark.parametrize("directed", (False, True))
async def test_difficulty_and_leader_recovery_authority(user_store, scoped_actor, monkeypatch, directed):
    target = scoped_actor.directed if directed else scoped_actor.undirected
    async with user_store.begin() as db:
        preset = await db.get(AgentTeamPreset, target.preset)
        preset.autonomy_enabled = True
        actor = await db.get(MailExternalActor, scoped_actor.id)
        scope = TeamGithubScope(preset_id=preset.id, repo_owner="fixture", repo_name="fixture", enabled=True,
                                repo_path="/fixture")
        session = MailAgentSession(member_id=target.member, source="mcp", session_key="fixture-leader")
        db.add_all([scope, session])
        await db.flush()
        item = GithubWorkItem(scope_id=scope.id, issue_number=12, issue_title="Fixture issue",
                              issue_url="https://example.test/fixture/issues/12", github_updated_at=datetime.utcnow())
        db.add(item)
        await db.flush()
        monkeypatch.setattr(recovery, "_fresh_leader", AsyncMock(return_value=SimpleNamespace(id=target.member)))
        monkeypatch.setattr(recovery, "hold_code", lambda: None)

        write_actor = difficulty._actor(db, "supervisor", scope, preset, None, None, actor.id, actor.token_hash, None)
        authorize = recovery._authorize(db, item, session)
        ctx = recovery._Ctx(item.id, item.issue_number, scope.id, target.member, session.id, preset.id, actor.id)
        if directed:
            assert (await write_actor)["actor_reference"] == f"external_actor:{actor.id}"
            assert (await authorize)[-1].id == actor.id
            await recovery._assert_authority(db, ctx)
        else:
            with pytest.raises(difficulty.CoordinationError, match="supervisor_actor_not_bound"):
                await write_actor
            with pytest.raises(recovery.LeaderRecoveryError, match="supervisor_not_bound"):
                await authorize
            with pytest.raises(recovery.LeaderRecoveryError, match="supervisor_not_bound"):
                await recovery._assert_authority(db, ctx)


@pytest.mark.parametrize("directed", (False, True))
async def test_campaign_submission_checks_current_team_scope(db, team, directed):
    campaign, actor = team.campaign, team.actor
    user = FactoryUser(github_login="pace-owner", display_name="Pace owner", role="member")
    db.add(user)
    await db.flush()
    actor.owner_user_id = user.id
    if directed:
        db.add(TeamDirector(preset_id=campaign.preset_id, user_id=user.id))
    campaign.status, campaign.finished_at = "finished", NOW
    db.add(CampaignSnapshot(campaign_id=campaign.id, version=1, payload=_payload(campaign),
                            calculation_version=snapshots.CALCULATION_VERSION, created_by="operator"))
    await db.commit()
    campaign_id, actor_id = campaign.id, actor.id
    await pace.ask_again(db, campaign_id, now=NOW)
    request_id = await db.scalar(select(CampaignPaceRequest.mail_root_id))
    if directed:
        assert (await pace.submit(db, request_id, _submission(), actor_id=actor_id, now=NOW))["author_role"] == "supervisor"
    else:
        with pytest.raises(pace.PaceError, match="campaign_summary_wrong_author"):
            await pace.submit(db, request_id, _submission(), actor_id=actor_id, now=NOW)
        assert (await db.get(MailMessage, request_id)).request_status == "pending"
