"""#1500: Mail and the four ways to publish a confirmed campaign snapshot."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.database import MailAgentSession, MailMessage
from app.services import campaign_finish_service as finish
from app.services import campaign_snapshot_service as snapshots
from app.services.agent_mail_service import agent_mail_service
from tests.agent_teams.test_campaign_asks import _answer, _ask, _supervisor_reply, team  # noqa: F401
from tests.agent_teams.test_campaign_finish import client, github, path, start  # noqa: F401
from tests.agent_teams.test_campaign_record import db, world  # noqa: F401
from tests.agent_teams.test_campaign_snapshot import _second_session
from tests.test_audit_via import SESSION_TOKEN, _session

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def hold_test_wakeups(monkeypatch):
    async def nudge(*args, **kwargs):
        return []

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", nudge)


@pytest_asyncio.fixture
async def live_member(db, team):
    db.add(MailAgentSession(
        member_id=team.leader.id, team_slot_id=team.leader_slot.id, team_preset_id=team.world.team,
        source="mcp", session_key="live-finish-fixture", mailbox_status="connected",
        capability_token_hash="fixture", last_seen_at=datetime.now(UTC).replace(tzinfo=None),
    ))
    await db.commit()


async def run_for(db, campaign):
    from app.models.database import CampaignFinishRun

    return await db.get(CampaignFinishRun, campaign.id, populate_existing=True)


async def final_for(db, campaign):
    await db.refresh(campaign)
    assert campaign.status == "finished"
    return await snapshots.latest(db, campaign.id)


async def test_finish_asks_each_role_once_and_all_valid_replies_freeze(db, team, client, github, live_member):
    campaign = team.campaign
    prior = await _ask(db, team, client=github)
    response = await start(client, campaign)
    assert response.status_code == 200 and response.json()["status"] == "finishing"
    run = await run_for(db, campaign)
    stage_id = response.json()["staged_snapshot_id"]
    roots = [await db.get(MailMessage, root_id) for root_id in run.request_ids]
    keys = {root.payload["agent_key"]: root.id for root in roots}
    assert {root.payload["agent_key"]: root.payload["role"] for root in roots} == {
        f"member:{team.leader.id}": "leader", f"member:{team.v1.id}": "verifier",
        f"member:{team.v2.id}": "verifier", f"supervisor:{team.actor.id}": "supervisor",
    }
    assert len(roots) == 4 and all(root.payload["snapshot_version_id"] == stage_id for root in roots)
    assert (await db.get(MailMessage, prior.id, populate_existing=True)).request_status == "superseded"
    assert (await start(client, campaign)).json() == response.json()
    assert list((await db.scalars(select(MailMessage.id).where(
        MailMessage.payload["snapshot_version_id"].as_integer() == stage_id))).all()) == run.request_ids
    for member in (team.leader, team.v1):
        await _answer(db, keys[f"member:{member.id}"], member)
    await _supervisor_reply(db, keys[f"supervisor:{team.actor.id}"], team.actor)
    assert await finish.advance(db, campaign.id) is None
    await _answer(db, keys[f"member:{team.v2.id}"], team.v2)
    assert await finish.advance(db, campaign.id) is not None
    final = await final_for(db, campaign)
    assert final.version == 1
    assert all((await run_for(db, campaign)).reply_ids)
    assert await finish.advance(db, campaign.id) is None
    assert (await final_for(db, campaign)).id == final.id


@pytest.mark.parametrize("duration", [None, 60])
async def test_deadline_freezes_at_default_or_director_duration(db, team, client, live_member, duration):
    campaign = team.campaign
    response = await start(client, campaign)
    assert response.status_code == 200
    staged = await finish.staged_snapshot(db, campaign.id)
    if duration is not None:
        changed = await client.patch(path(campaign) + "/time-limit", json={"duration_seconds": duration})
        assert changed.status_code == 200, changed.text
    deadline = staged.created_at + timedelta(seconds=duration or 7200)
    assert (await run_for(db, campaign)).deadline_at == deadline
    assert await finish.advance(db, campaign.id, now=deadline - timedelta(microseconds=1)) is None
    assert await finish.advance(db, campaign.id, now=deadline) is not None
    assert (await final_for(db, campaign)).version == 1
    assert (await run_for(db, campaign)).reply_ids == [None] * 4


async def test_known_absence_of_live_sessions_freezes_during_confirmation(db, team, client):
    response = await start(client, team.campaign)
    assert response.status_code == 200 and response.json()["status"] == "finished"
    assert len((await run_for(db, team.campaign)).request_ids) == 4
    assert (await final_for(db, team.campaign)).version == 1


async def test_unknown_native_liveness_does_not_freeze(db, team, client, monkeypatch):
    async def unknown(*args, **kwargs):
        return SimpleNamespace(slots=[SimpleNamespace(state="unknown", reason="binding_changed")])

    monkeypatch.setattr(finish, "observe_team", unknown, raising=False)
    response = await start(client, team.campaign)
    assert response.status_code == 200 and response.json()["status"] == "finishing"
    assert await finish.advance(db, team.campaign.id) is None
    assert await snapshots.latest(db, team.campaign.id) is None


async def test_director_only_controls_and_repeat_freeze(db, team, client, tmp_path, live_member):
    campaign = team.campaign
    assert (await start(client, campaign)).status_code == 200
    await _session(db, tmp_path)
    for method, suffix, body in (("PATCH", "/time-limit", {"duration_seconds": 60}),
                                ("POST", "/freeze-now", {})):
        assert (await client.request(method, path(campaign) + suffix, json=body,
                                     headers={"X-Synth-City-Operator-Token": ""})).status_code == 401
        refused = await client.request(method, path(campaign) + suffix, json=body,
                                       headers={"X-Synth-City-Session-Token": SESSION_TOKEN})
        assert refused.status_code == 403 and "director_action_not_via_mail" in refused.text
    assert await snapshots.latest(db, campaign.id) is None
    first = await client.post(path(campaign) + "/freeze-now")
    assert first.status_code == 200, first.text
    assert (await client.post(path(campaign) + "/freeze-now")).json() == first.json()
    assert (await final_for(db, campaign)).version == 1


async def test_extension_fences_a_previously_due_timeout(db, team, client, live_member, monkeypatch):
    campaign = team.campaign
    assert (await start(client, campaign)).status_code == 200
    deadline = (await run_for(db, campaign)).deadline_at
    publish = finish._publish

    async def extend_before_publication(*args, **kwargs):
        assert (await client.patch(path(campaign) + "/time-limit", json={"duration_seconds": 14400})).status_code == 200
        return await publish(*args, **kwargs)

    monkeypatch.setattr(finish, "_publish", extend_before_publication)
    assert await finish.advance(db, campaign.id, now=deadline) is None
    assert await snapshots.latest(db, campaign.id) is None


async def test_the_poller_enrolls_a_pre_upgrade_finish_once(db, team, client, live_member, tmp_path):
    campaign = team.campaign
    assert (await start(client, campaign)).json()["status"] == "finishing"
    run = await run_for(db, campaign)
    for root_id in run.request_ids:
        await db.delete(await db.get(MailMessage, root_id))
    await db.delete(run)
    await db.commit()  # State left by #1261, with its staged version and no finish run.
    engine, sessions = await _second_session(tmp_path)
    try:
        await finish.poll_once(sessions)
        recovered = (await run_for(db, campaign)).request_ids
        assert len(recovered) == 4
        await finish.poll_once(sessions)
        assert (await run_for(db, campaign)).request_ids == recovered
    finally:
        await engine.dispose()
