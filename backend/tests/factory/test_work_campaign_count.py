"""DP-C4 (#2682): the Work page shows the campaign count from stored facts and never asks GitHub."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from sqlalchemy import update

from app.models.database import AgentTeamPreset, Campaign, CampaignSnapshot, GithubWorkItem, TeamGithubScope
from app.models.schemas import FactoryMetricSample
from app.services import campaign_snapshot_service as snapshots
from app.services import factory_audit_service as audit
from app.services import shared_read_cache
from app.services.agent_team_campaign_service import AgentTeamCampaignService
from app.services.agent_team_summary_service import agent_team_summary_service
from app.services.github_client import github_client
from tests.agent_teams.test_agent_team_campaign import store_readings
from tests.auth_clients import gated_app, member

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

START = datetime(2026, 9, 1, 12)
END = START + timedelta(days=10)


@pytest.fixture(autouse=True)
def github_down(monkeypatch):
    """Each request of the real client goes through ``_client``: a page that asks GitHub fails."""
    down = Mock(side_effect=AssertionError("the Work page asked GitHub"))
    monkeypatch.setattr(github_client, "_client", down)
    monkeypatch.setattr(agent_team_summary_service, "campaign", AgentTeamCampaignService())
    monkeypatch.setattr(shared_read_cache, "READ_TTL_SECONDS", 0)  # each read computes again
    return down


@pytest_asyncio.fixture
async def client(factory_store):
    """A signed-in member at the real app."""
    with gated_app(factory_store.maker) as app:
        async with factory_store.maker() as db, member(app, db) as caller:
            yield caller


async def campaign_team(store, *repos):
    async with store.maker() as db:
        team = AgentTeamPreset(name="Counted", autonomy_enabled=True)
        db.add(team)
        await db.flush()
        campaign = Campaign(preset_id=team.id, team_context_key=await audit.context_key_for(db, "team", team.id),
                            selector="milestone:current", started_at=START)
        scopes = {repo: TeamGithubScope(preset_id=team.id, repo_owner="acme", repo_name=repo,
                                        repo_path=f"/fake/{repo}", enabled=True, created_at=START) for repo in repos}
        db.add_all([campaign, *scopes.values()])
        await db.commit()
        return SimpleNamespace(team=team.id, campaign=campaign.id,
                               scopes={repo: scope.id for repo, scope in scopes.items()})


def work(scope_id, number, status="pending", **fields):
    fields.setdefault("created_at", START + timedelta(hours=1))
    return GithubWorkItem(scope_id=scope_id, issue_number=number, issue_title=f"Work {number}",
                          issue_url=f"https://github.com/acme/one/issues/{number}", github_updated_at=START,
                          dispatch_status=status, **fields)


async def add(store, *rows):
    async with store.maker() as db:
        db.add_all(rows)
        await db.commit()


async def change(store, model, row_id, **values):
    async with store.maker() as db:
        await db.execute(update(model).where(model.id == row_id).values(**values))
        await db.commit()


async def read(store, at=START + timedelta(days=1), labels=None, **repos):
    """One round of the reading job. A repository that is not named stays unread; a negative number is closed."""
    async def issues(owner, repo, number):
        return [{"number": abs(n), "title": f"Issue {abs(n)}", "state": "closed" if n < 0 else "open",
                 "state_reason": "completed" if n < 0 else None,
                 "labels": [{"name": name} for name in (labels or {}).get(abs(n), ())]} for n in repos[repo]]

    client = SimpleNamespace(list_milestones=AsyncMock(return_value=[{"number": 7, "title": "current"}]),
                             list_milestone_issues=issues)
    async with store.maker() as db:
        await store_readings(db, client, at=at.replace(tzinfo=timezone.utc), every_scope=False)


async def page(client, ids, **params):
    response = await client.get("/api/v1/factory/work-items", params={"campaign_id": ids.campaign, **params})
    assert response.status_code == 200, response.text
    return response.json()


def numbers(rows):
    return sorted(row["item"]["issue_number"] if "item" in row else row["issue_number"] for row in rows)


@pytest.mark.parametrize("read_one", [False, True], ids=["no-reading", "one-unread"])
async def test_work_page_answers_when_github_is_down(client, factory_store, github_down, read_one):
    ids = await campaign_team(factory_store, "one", "two")
    await add(factory_store, work(ids.scopes["one"], 1), work(ids.scopes["two"], 9, "dispatched"))
    if read_one:
        await read(factory_store, one=[1, 2])

    body = await page(client, ids)
    campaign = body["campaign"]
    assert numbers(body["items"]) == [1, 9] and campaign["in_scope"] is None
    if read_one:
        assert (campaign["note"], campaign["counts"]["total"], numbers(campaign["not_started"])) == ("partial", 2, [2])
    else:
        assert campaign["note"] == "reading" and "counts" not in campaign and "not_started" not in campaign
    github_down.assert_not_called()


async def test_work_overview_and_team_row_show_the_same_total(client, factory_store):
    ids = await campaign_team(factory_store, "one", "two")
    await add(factory_store, work(ids.scopes["one"], 1, "merged", auto_merged_at=START + timedelta(hours=2)),
              work(ids.scopes["two"], 9, "dispatched"))
    await read(factory_store, one=[1, 2, -3], two=[9])

    totals = []
    for params in ({}, {"scope_id": ids.scopes["one"]}):  # the team row, and the Overview card of one repository
        response = await client.get(f"/api/v1/agent-teams/presets/{ids.team}/summary", params=params)
        summary = response.json()["campaign"]
        shown = (await page(client, ids, **params))["campaign"]
        assert (shown["in_scope"], shown["done"], shown["counts"]) == (
            summary["in_scope_count"], summary["done_count"], summary["counts"])
        totals.append(shown["in_scope"])
    assert totals == [3, 2]


async def test_two_factories_share_one_milestone(client, factory_store):
    ids = await campaign_team(factory_store, "one")
    scope, started = ids.scopes["one"], START + timedelta(hours=2)
    await change(factory_store, TeamGithubScope, scope, dispatch_label="own-ready", other_ready_labels=["their-ready"])
    await add(factory_store, work(scope, 1, "merged", auto_merged_at=started),  # its labels changed later
              work(scope, 2, "dispatched", first_brief_at=started), work(scope, 3, "cancelled", first_brief_at=started),
              work(scope, 4))  # queued, never begun
    theirs = {number: ["their-ready"] for number in range(1, 7)}
    await read(factory_store, labels=theirs | {7: ["their-ready", "own-ready"]}, one=[1, 2, 3, 4, 5, -6, 7, 8])

    async def both():
        summary = (await client.get(f"/api/v1/agent-teams/presets/{ids.team}/summary")).json()["campaign"]
        return summary, await page(client, ids)

    summary, body = await both()

    counts = {"done": 1, "under_way": 1, "attention": 0, "held_or_queued": 0, "not_started": 3, "total": 5,
              "with_another_factory": 3}
    assert summary["counts"] == body["campaign"]["counts"] == counts
    assert (summary["in_scope_count"], summary["not_started_count"], summary["closed_without_delivery_count"]) == (
        5, 3, 0)
    assert numbers(body["campaign"]["not_started"]) == [3, 7, 8]
    assert numbers(body["items"]) == [1, 2, 3, 4]  # the queued row of the other factory stays visible

    await change(factory_store, Campaign, ids.campaign, status="finished", finished_at=END)
    assert (await page(client, ids))["campaign"]["counts"] == counts


async def test_replaced_rows_are_not_counted_twice(client, factory_store):
    ids = await campaign_team(factory_store, "one")
    scope = ids.scopes["one"]
    await add(factory_store, work(scope, 1, "escalated", milestone_replaced_at=START + timedelta(hours=2)),
              work(scope, 1))
    await read(factory_store, one=[1])

    body = await page(client, ids)

    assert (body["total"], body["campaign"]["in_scope"], body["campaign"]["counts"]["held_or_queued"]) == (1, 1, 1)
    everything = await client.get("/api/v1/factory/work-items", params={"team_id": ids.team})
    assert everything.json()["total"] == 2  # history stays in the All time scope


async def test_not_started_list_matches_its_group(client, factory_store):
    ids = await campaign_team(factory_store, "one")
    scope = ids.scopes["one"]
    await add(factory_store, work(scope, 1, "cancelled"),
              work(scope, 2, "escalated", milestone_replaced_at=START + timedelta(hours=2)), work(scope, 3))
    await read(factory_store, one=[1, 2, 3, 4])

    campaign = (await page(client, ids))["campaign"]

    assert numbers(campaign["not_started"]) == [1, 2, 4] and campaign["counts"]["not_started"] == 3


async def test_finished_campaign_keeps_its_own_reading(client, factory_store):
    ids = await campaign_team(factory_store, "one")
    await add(factory_store, work(ids.scopes["one"], 1))
    await read(factory_store, one=[1, 2])
    await change(factory_store, Campaign, ids.campaign, status="finished", finished_at=END)
    async with factory_store.maker() as db:
        db.add(Campaign(preset_id=ids.team, team_context_key=await audit.context_key_for(db, "team", ids.team),
                        selector="milestone:current", started_at=END))
        await db.commit()
    await read(factory_store, at=END + timedelta(days=1), one=[1, 2, 3, 4])

    body = await page(client, ids)
    campaign = body["campaign"]
    assert (campaign["in_scope"], campaign["observed_at"]) == (2, "2026-09-02T12:00:00Z")
    assert numbers(body["items"]) == [1] and numbers(campaign["not_started"]) == [2]


async def test_delivery_in_the_next_campaign_does_not_change_the_last_one(client, factory_store):
    ids = await campaign_team(factory_store, "one")
    item = work(ids.scopes["one"], 1, "dispatched")
    await add(factory_store, item)
    await read(factory_store, one=[1, 2])
    await change(factory_store, Campaign, ids.campaign, status="finished", finished_at=END)
    before = (await page(client, ids))["campaign"]

    await change(factory_store, GithubWorkItem, item.id, dispatch_status="merged",
                 auto_merged_at=END + timedelta(days=1))
    after = (await page(client, ids))["campaign"]

    assert after == before and (before["done"], before["counts"]["under_way"]) == (0, 1)


def finish_record(ids, *repos, total=6):
    """What Finish stored: its counts and the repositories that the campaign had then."""
    result = snapshots.Snapshot(
        campaign_id=ids.campaign, selector="milestone:current", started_at=START, as_of=END,
        calculation_version="test", recorded_coverage=[], metrics=[
            FactoryMetricSample(name=name, counting_unit="issue", value=value)
            for name, value in (("issues_in_scope", total), ("merged", 5))],
        repositories=[snapshots.SnapshotRepository(repo=f"acme/{repo}", issues=None, complete=True)
                      for repo in repos])
    return CampaignSnapshot(campaign_id=ids.campaign, version=1, purpose=snapshots.FINAL,
                            calculation_version="test", payload=result.model_dump(mode="json"), created_by="operator")


@pytest.mark.parametrize("repository", ["joins", "leaves"])
async def test_finished_campaign_keeps_its_count_when_repositories_change(client, factory_store, repository):
    ids = await campaign_team(factory_store, "one", "two")
    await read(factory_store, one=[1, 2, 3], two=[8, 9])
    await change(factory_store, Campaign, ids.campaign, status="finished", finished_at=END)
    await add(factory_store, finish_record(ids, "one", "two"))
    async with factory_store.maker() as db:
        if repository == "joins":
            db.add(TeamGithubScope(preset_id=ids.team, repo_owner="acme", repo_name="later",
                                   repo_path="/fake/later", created_at=END + timedelta(days=1)))
        else:  # its reading goes with it
            await db.delete(await db.get(TeamGithubScope, ids.scopes["two"]))
        await db.commit()

    campaign = (await page(client, ids))["campaign"]

    expected = (5, None) if repository == "joins" else (None, "partial")
    assert (campaign["in_scope"], campaign.get("note")) == expected


@pytest.mark.parametrize("stored, expected", [
    (6, (6, 5, None)), (None, (None, 5, "not_recorded")), ("nothing", (None, 1, "not_recorded")),
], ids=["finish-result", "finish-result-without-total", "nothing-stored"])
async def test_campaign_finished_before_the_upgrade_says_not_recorded(client, factory_store, stored, expected):
    ids = await campaign_team(factory_store, "one")
    scope = ids.scopes["one"]
    left = work(scope, 2, "cancelled")
    await add(factory_store, work(scope, 1, "merged", auto_merged_at=START + timedelta(days=1)), left,
              work(scope, 3), work(scope, 4, "merged", auto_merged_at=START - timedelta(days=1),
                                   created_at=START - timedelta(days=2)))
    async with factory_store.maker() as db:
        await audit.record_event(
            db, event_kind="stopped_work_item_ended", source="test", occurred_at=START + timedelta(days=2),
            actor=audit.derive_actor(actor_kind="operator"), item_id=left.id, action_outcome="applied",
            after_values={"dispatch_status": "cancelled", "outcome": "deferred"})
        await db.commit()
    await change(factory_store, Campaign, ids.campaign, status="finished", finished_at=END)
    if stored != "nothing":
        await add(factory_store, finish_record(ids, "one", total=stored))
    body = await page(client, ids)

    campaign = body["campaign"]
    assert numbers(body["items"]) == [1, 2] and "not_started" not in campaign
    assert (campaign["in_scope"], campaign["done"], campaign.get("note")) == expected
