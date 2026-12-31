"""#1261 part 1: confirm, persist and atomically freeze a campaign."""
import asyncio
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.api.v1 import campaigns as routes
from app.main import app
from app.models.database import Campaign, CampaignSnapshot, FactoryAuditEvent, GithubWorkItem, TeamGithubScope
from app.services import campaign_finish_service as finish
from app.services import campaign_record_service as records
from app.services import campaign_snapshot_service as snapshots
from tests.agent_teams.conftest import app_on
from tests.agent_teams.test_campaign_record import FakeGithub, _issue, db as db, world as world
from tests.agent_teams.test_campaign_snapshot import OPERATOR, SYSTEM, T0, _deliver, _second_session
from tests.auth_clients import director, emergency_key

pytestmark = pytest.mark.asyncio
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
async def client(db, world, github):
    """A Director of the campaign's team."""
    with app_on(db) as app:
        async with director(app, db, world.team) as person:
            yield person


def path(campaign):
    return f"/api/v1/agent-teams/campaigns/{campaign.id}/finish"


async def start(client, campaign, expected=OPEN, other=None, **kwargs):
    split = {} if other is None else {"expected_other_factory_issues": other}
    return await client.post(path(campaign), json={"confirm": "FINISH", "expected_open_issues": expected, **split},
                             **kwargs)


@pytest.mark.invariant
async def test_finish_requires_direct_operator_and_confirmation(client, nobody, agent_token, db, campaign):
    refusal = await nobody.get(path(campaign))
    assert refusal.status_code == 401 and "signin_required" in refusal.text
    async with emergency_key(app) as key:
        refusal = await start(key, campaign, headers={"X-Synth-City-Operator-Token": "wrong"})
    assert refusal.status_code == 401
    from_agent = await agent_token(campaign.preset_id)
    refusal = await client.get(path(campaign), headers=from_agent)
    assert refusal.status_code == 403 and "director_action_not_via_mail" in refusal.text
    refusal = await start(client, campaign, headers=from_agent)
    assert refusal.status_code == 403 and "director_action_not_via_mail" in refusal.text
    refusal = await client.post(path(campaign), json={"expected_open_issues": OPEN})
    assert refusal.status_code == 400 and "director_confirmation_required" in refusal.text
    await db.refresh(campaign)
    assert campaign.status == "active"
    assert await db.scalar(select(CampaignSnapshot.id)) is None


@pytest.mark.invariant
async def test_another_factorys_open_issues_do_not_hold_the_finish(
    client, db, world, campaign, github, tmp_path, monkeypatch,
):
    github.close_issue = AsyncMock()
    theirs = _issue("a1", 3, labels=("v4.4", "their-ready"))
    github.labelled["a1"] = [_issue("a1", 2, state="closed"), theirs]

    async def measured(cached=False, repository=None):
        snapshot = await snapshots.build_snapshot(db, campaign, github, cached=cached, repository=repository)
        values = {sample.name: sample.value for sample in snapshot.metrics}
        return snapshot.ready_to_finish, values["issues_in_scope"], values.get("with_another_factory")

    assert await measured() == (False, 1, None)  # the closed issue was never in the scope
    scope = await db.get(TeamGithubScope, world.scopes["a1"])
    scope_id, own_label = scope.id, scope.dispatch_label
    scope.other_ready_labels = ["their-ready"]
    await db.commit()
    assert await measured(cached=True) == (True, 0, 1)
    assert (await measured(repository="o/a1"))[1:] == (0, 1)  # one repository: the same counts
    full = await snapshots.build_snapshot(db, campaign, github, cached=False)
    assert [row.issue_count.value for row in full.repositories if row.repo.lower() == "o/a1"] == [0]

    # Another team of this factory begins the work: the cached reading sees it, and the issue is own.
    other_team = TeamGithubScope(preset_id=world.other, repo_owner="o", repo_name="a1", repo_path="/private/b-a1",
                                 enabled=True)
    db.add(other_team)
    await db.flush()
    begun = GithubWorkItem(scope_id=other_team.id, issue_number=3, issue_title="Issue 3", issue_url="https://x/a1/3",
                           github_updated_at=T0, dispatch_status="dispatched", first_brief_at=T0)
    db.add(begun)
    await db.commit()
    assert await measured(cached=True) == (False, 1, None)
    await db.delete(begun)
    await db.commit()

    github.labelled["a1"].append(_issue("a1", 4))  # an own issue still holds it
    assert await measured() == (False, 1, 1)
    # A delivery stays own after its work row is gone, also when GitHub shows the issue open with their label.
    await _deliver(db, world.items[("a1", 1)], T0)
    await db.delete(await db.get(GithubWorkItem, world.items[("a1", 1)]))
    await db.commit()
    github.labelled["a1"].append(_issue("a1", 1, labels=("v4.4", "their-ready")))
    preview = await client.get(path(campaign))
    assert [(issue["issue_number"], issue.get("other_factory", False)) for issue in preview.json()["open_issues"]] == [
        (1, False), (3, True), (4, False)]

    # The Director confirms every open issue and the split between the factories, as it is now.
    everything, split = [["o/a1", 1], ["o/a1", 3], ["o/a1", 4]], [["o/a1", 3]]

    async def refused(expected, other=None):
        answer = await start(client, campaign, expected=expected, other=other)
        assert answer.status_code == 409 and answer.json()["detail"] == "campaign_finish_preview_changed", answer.text

    await refused([["o/a1", 4]], split)
    await refused(everything)  # a request without the split
    await refused(everything, [["o/a1", 4]])
    github.labelled["a1"][1] = _issue("a1", 3, labels=("v4.4", "their-ready", own_label))
    await refused(everything, split)  # the issue became own after the preview
    github.labelled["a1"][1] = theirs

    commit = db.commit
    engine, maker = await _second_session(tmp_path)

    build, built = snapshots.build_snapshot, []

    async def built_snapshot(*args, **kwargs):
        built.append(await build(*args, **kwargs))
        return built[-1]

    async def relabel_after_observation():
        await commit()
        if not built:  # an earlier commit, inside the reading
            return
        async with maker() as other:
            await other.execute(update(TeamGithubScope).where(TeamGithubScope.id == scope_id)
                                .values(other_ready_labels=[]))
            await other.commit()

    elsewhere, readings = finish._elsewhere, []

    async def recorded(*args):
        readings.append(await elsewhere(*args))
        return readings[-1]

    try:
        with monkeypatch.context() as hook:
            hook.setattr(db, "commit", relabel_after_observation)
            hook.setattr(finish, "_elsewhere", recorded)
            hook.setattr(snapshots, "build_snapshot", built_snapshot)
            await refused(everything, split)  # it changed between the reading and the write
    finally:
        await engine.dispose()
    assert readings == [{("o/a1", 3)}, set()]  # the first check passed; the one before the write refused
    await db.execute(update(TeamGithubScope).where(TeamGithubScope.id == scope_id)
                     .values(other_ready_labels=["their-ready"]))
    await db.commit()
    await db.refresh(campaign)  # the refused write rolled back

    finished = await start(client, campaign, expected=everything, other=split)
    assert finished.status_code == 200, finished.text
    github.close_issue.assert_not_awaited()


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
