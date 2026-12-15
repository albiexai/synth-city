"""#1261 part 1: confirm, persist and atomically freeze a campaign."""
import asyncio

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.api.v1 import campaigns as routes
from app.config import settings
from app.database import get_db
from app.main import app
from app.models.database import Campaign, CampaignSnapshot, FactoryAuditEvent
from app.services import campaign_finish_service as finish
from app.services import campaign_record_service as records
from app.services import campaign_snapshot_service as snapshots
from tests.agent_teams.test_campaign_record import FakeGithub, _issue, db as db, world as world
from tests.agent_teams.test_campaign_snapshot import OPERATOR, SYSTEM, T0, _second_session
from tests.test_audit_via import SESSION_TOKEN, _session

pytestmark = pytest.mark.asyncio
OPERATOR_KEY = "campaign-finish-test-operator-key"
OPEN = [["o/a1", 1]]
OPEN_ISSUE = {"repo": "o/a1", "issue_number": 1, "title": "Issue 1", "state": "open"}


@pytest.fixture(autouse=True)
def live_campaign_members(monkeypatch):
    async def has_live_members(*args, **kwargs):
        return False

    monkeypatch.setattr(finish, "no_live_sessions", has_live_members)


@pytest_asyncio.fixture
async def campaign(db, world):
    return await records.start(db, world.team, "label:v4.4", started_at=T0, actor=OPERATOR)


@pytest_asyncio.fixture
async def github(monkeypatch):
    client = FakeGithub(labelled={"a1": [_issue("a1", 1), _issue("a1", 2, state="closed")], "a2": []})
    monkeypatch.setattr(routes, "github_client", client, raising=False)
    return client


@pytest_asyncio.fixture
async def client(db, github, monkeypatch):
    monkeypatch.setattr(settings, "operator_token", OPERATOR_KEY)

    async def override():
        yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, override)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 headers={"X-Synth-City-Operator-Token": OPERATOR_KEY}) as session:
        yield session


def path(campaign):
    return f"/api/v1/agent-teams/campaigns/{campaign.id}/finish"


async def start(client, campaign, expected=OPEN, **kwargs):
    return await client.post(path(campaign), json={"confirm": "FINISH", "expected_open_issues": expected}, **kwargs)


@pytest.mark.invariant
async def test_finish_requires_direct_operator_and_confirmation(client, db, campaign, tmp_path):
    refusal = await client.get(path(campaign), headers={"X-Synth-City-Operator-Token": ""})
    assert refusal.status_code == 401 and "operator_token_required" in refusal.text
    refusal = await start(client, campaign, headers={"X-Synth-City-Operator-Token": "wrong"})
    assert refusal.status_code == 401
    await _session(db, tmp_path)
    refusal = await client.get(path(campaign), headers={"X-Synth-City-Session-Token": SESSION_TOKEN})
    assert refusal.status_code == 403 and "director_action_not_via_mail" in refusal.text
    refusal = await start(client, campaign, headers={"X-Synth-City-Session-Token": SESSION_TOKEN})
    assert refusal.status_code == 403 and "director_action_not_via_mail" in refusal.text
    refusal = await client.post(path(campaign), json={"expected_open_issues": OPEN})
    assert refusal.status_code == 400 and "director_confirmation_required" in refusal.text
    await db.refresh(campaign)
    assert campaign.status == "active"
    assert await db.scalar(select(CampaignSnapshot.id)) is None


@pytest.mark.invariant
async def test_finish_requires_current_complete_open_issue_observation(client, db, campaign, github):
    preview = await client.get(path(campaign))
    assert preview.status_code == 200, preview.text
    assert preview.json()["open_issues"] == [OPEN_ISSUE]
    github.labelled["a2"].append(_issue("a2", 3))
    refusal = await start(client, campaign)
    assert refusal.status_code == 409 and "campaign_finish_preview_changed" in refusal.text
    github.broken.add("a2")
    refusal = await start(client, campaign, expected=[])
    assert refusal.status_code == 409 and "campaign_finish_membership_incomplete" in refusal.text
    await db.refresh(campaign)
    assert campaign.status == "active"
    assert await db.scalar(select(CampaignSnapshot.id)) is None


async def test_finish_preview_uses_the_correction_and_rejects_an_in_flight_selector_change(
    client, db, campaign, github, tmp_path, monkeypatch,
):
    campaign_id = campaign.id
    original = campaign.selector
    corrected = original + " -label:clients"
    github.labelled["a1"].append(_issue("a1", 3, labels=("v4.4", "clients")))
    preview = await client.get(path(campaign))
    assert [issue["issue_number"] for issue in preview.json()["open_issues"]] == [1, 3]

    commit = db.commit
    engine, maker = await _second_session(tmp_path)

    async def correct_after_observation():
        await commit()
        async with maker() as other:
            await records.adjust_selector(other, campaign_id, selector=corrected,
                                          expected_selector=original, actor=OPERATOR)

    # Finish ends its read transaction before its compare-and-set. Correct the selector in that window.
    try:
        with monkeypatch.context() as hook:
            hook.setattr(db, "commit", correct_after_observation)
            refusal = await start(client, campaign, expected=[["o/a1", 1], ["o/a1", 3]])
    finally:
        await engine.dispose()
    assert refusal.status_code == 409 and refusal.json()["detail"] == "campaign_finish_preview_changed"
    await db.refresh(campaign)
    assert (campaign.status, campaign.selector) == ("active", corrected)
    assert await db.scalar(select(CampaignSnapshot.id)) is None
    updated = await client.get(path(campaign))
    assert updated.json()["open_issues"] == [OPEN_ISSUE]


@pytest.mark.invariant
async def test_first_freeze_survives_restart_and_keeps_early_open_issues(client, campaign, github, tmp_path):
    result = await start(client, campaign)
    assert result.status_code == 200, result.text
    started = result.json()
    assert started["status"] == "finishing"
    assert started["open_issues"] == [OPEN_ISSUE]
    github.labelled["a1"][0]["state"] = "closed"
    reads = github.read.copy()
    assert (await start(client, campaign)).json() == started
    preview = await client.get(path(campaign))
    assert preview.status_code == 200 and preview.json() == started
    assert github.read == reads
    campaign_id = campaign.id
    engine, maker = await _second_session(tmp_path)
    try:
        async with maker() as restarted:
            stored = await restarted.get(Campaign, campaign_id)
            assert stored.status == "finishing" and stored.finished_at is None
            staged = await finish.staged_snapshot(restarted, campaign_id)
            assert staged.id == started["staged_snapshot_id"]
            assert staged.payload["early_open_issues"] == [OPEN_ISSUE]
            assert await finish.preview(restarted, campaign_id, github) == started
            assert github.read == reads
            assert await snapshots.latest(restarted, campaign_id) is None
            for actor in (SYSTEM, OPERATOR | {"via": "mail_tool"}):
                with pytest.raises(records.CampaignError, match="campaign_finish_director_only"):
                    await finish.freeze(restarted, campaign_id, actor=actor)
            assert stored.status == "finishing"
            finishing_events = await restarted.scalars(select(FactoryAuditEvent).where(
                FactoryAuditEvent.event_kind == "campaign_finishing",
                FactoryAuditEvent.correlation_id == f"campaign:{campaign_id}",
            ))
            (finishing_event,) = finishing_events.all()
            assert finishing_event.after_values == {"status": "finishing"}

        async def freeze():
            async with maker() as worker:
                return await finish.freeze(worker, campaign_id, actor=OPERATOR)

        first, second = await asyncio.gather(freeze(), freeze())
        assert first == second == await freeze()
        assert first.model_dump(mode="json")["early_open_issues"] == [OPEN_ISSUE]
        async with maker() as restarted:
            stored = await restarted.get(Campaign, campaign_id)
            assert stored.status == "finished" and stored.finished_at is not None
            assert stored.finished_by == OPERATOR["actor_reference"]
            final = await snapshots.latest(restarted, campaign_id)
            assert final.version == 1
            assert final.payload | {"lessons": None} == staged.payload
            assert final.payload["lessons"]["views"] == []
            assert final.payload["early_open_issues"] == [OPEN_ISSUE]
            versions = await restarted.scalars(select(CampaignSnapshot.version).where(
                CampaignSnapshot.campaign_id == campaign_id).order_by(CampaignSnapshot.version))
            assert versions.all() == [0, 1]
            recalculated = await snapshots.recompute(restarted, stored, github, actor=OPERATOR)
            assert recalculated.early_open_issues == first.early_open_issues
    finally:
        await engine.dispose()


@pytest.mark.invariant
async def test_freeze_rolls_back_status_and_version_if_publication_fails(client, db, campaign, monkeypatch):
    assert (await start(client, campaign)).status_code == 200
    campaign_id = campaign.id

    async def fail_transition(*args):
        await db.flush()
        raise RuntimeError("publication interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(finish, "_record_transition", fail_transition)
        with pytest.raises(RuntimeError, match="publication interrupted"):
            await finish.freeze(db, campaign_id, actor=OPERATOR)

    await db.refresh(campaign)
    assert campaign.status == "finishing" and campaign.finished_at is None
    assert await snapshots.latest(db, campaign_id) is None
    await finish.freeze(db, campaign_id, actor=OPERATOR)
    assert (await snapshots.latest(db, campaign_id)).version == 1
