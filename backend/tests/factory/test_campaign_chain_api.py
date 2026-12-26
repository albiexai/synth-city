"""#2713: the chain of a campaign, read from the database for all readers. The route and its readers are #3123."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select

from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, Campaign, DependencyDisplayDecision, FactoryContextKey, GithubWorkItem,
    TeamGithubScope,
)
from app.services import factory_audit_service as audit
from app.services.campaign_chain_service import Pull, read_chain
from app.services.dependency_rules import BaseTarget, to_json
from app.services.factory_projection_service import FactoryReadError
from app.services.issue_links_service import Blocker, IssueLinks, store_links
from tests.agent_teams.test_agent_team_campaign import store_readings
from tests.agent_teams.test_dependency_rules import COMPLETED, ELSEWHERE, OPEN, REOPENED, judge
from tests.factory.test_work_campaign_count import (  # noqa: F401  (fixtures and helpers of the Work page tests)
    END, START, add, campaign_team, change, client, github_down, page, work,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

LABEL = "albiex-synth-city-ready"


def listed(number, *labels, closed=None, reason=None):
    return {"number": number, "title": f"Issue {number}", "state": "closed" if closed else "open",
            "state_reason": closed or reason, "labels": [{"name": name} for name in labels]}


async def reading(store, **repos):
    """One round of the reading job with these issues. A repository that is not named stays unread.

    This fake cannot give links, so the decisions that the job makes from them are removed: a test adds its own.
    """
    async def issues(owner, repo, number):
        return repos[repo]

    github = SimpleNamespace(list_milestones=AsyncMock(return_value=[{"number": 7, "title": "current"}]),
                             list_milestone_issues=issues)
    async with store.maker() as db:
        await store_readings(db, github, at=(START + timedelta(days=1)).replace(tzinfo=timezone.utc),
                             every_scope=False)
        await db.execute(delete(DependencyDisplayDecision))
        await db.commit()


def blocker(number, state=OPEN):
    return Blocker("acme/one", None, number, f"Issue {number}", *state)


def decided(number, *blockers, **facts):
    """What the poll or the reading job decided for issue ``number`` of acme/one."""
    target = BaseTarget("acme/one", None, "main", None)
    return replace(judge(*blockers, target=target, **facts), issue=("acme/one", number))


def held(evaluation):
    return {"dependency_hold": to_json(evaluation), "dependency_checked_at": evaluation.observed_at}


async def linked(store, links, *, complete=True):
    at = (START + timedelta(days=2)).replace(tzinfo=timezone.utc)  # after the job's own failed attempt
    async with store.maker() as db:
        await store_links(db, "acme/one", [
            IssueLinks(("acme/one", number), "read", complete, len(found), tuple(found), at)
            for number, found in links.items()], started_at=at)


async def shown(store, scope_id, *decisions):
    async with store.maker() as db:
        base_ref = (await db.get(TeamGithubScope, scope_id)).base_ref
        db.add_all(DependencyDisplayDecision(
            scope_id=scope_id, issue_number=each.issue[1], observed_at=each.observed_at,
            evaluation={**to_json(each), "base_ref": base_ref}) for each in decisions)
        await db.commit()


async def merged(store, scope_id, number, pull, at):
    """The ledger's record that this pull request delivered the issue."""
    async with store.maker() as db:
        item = await db.scalar(select(GithubWorkItem).where(
            GithubWorkItem.scope_id == scope_id, GithubWorkItem.issue_number == number))
        await audit.record_merged_delivery(
            db, item, {"number": pull, "merged_at": f"{at.isoformat()}Z"}, source="watcher")
        await db.commit()


async def chain_of(store, campaign_id, scope_id=None):
    async with store.maker() as db:
        return await read_chain(db, campaign_id, scope_id)


def numbers(result):
    return sorted(station.issue.key[1] for station in result.chain.stations)


def states(result):
    return {station.issue.key[1]: set(station.issue.states) for station in result.chain.stations}


async def test_two_repositories_ask_for_a_choice(factory_store):
    ids = await campaign_team(factory_store, "one", "two")
    await reading(factory_store, one=[listed(1)], two=[listed(2)])

    choice = await chain_of(factory_store, ids.campaign)
    chosen = await chain_of(factory_store, ids.campaign, ids.scopes["two"])

    assert choice.repositories == ((ids.scopes["one"], "acme/one"), (ids.scopes["two"], "acme/two"))
    assert (choice.scope_id, choice.chain, choice.note, choice.pulls) == (None, None, None, {})
    assert (chosen.scope_id, numbers(chosen)) == (ids.scopes["two"], [2])


async def test_no_reading_yet(factory_store):
    ids = await campaign_team(factory_store, "one")
    await add(factory_store, work(ids.scopes["one"], 1, "dispatched"))

    result = await chain_of(factory_store, ids.campaign)

    assert (result.scope_id, result.note, result.observed_at, result.links_read_at) == (
        ids.scopes["one"], "reading", None, None)
    assert result.chain.stations == ()


async def test_never_calls_github(factory_store, github_down):
    ids = await campaign_team(factory_store, "one")
    await add(factory_store, work(ids.scopes["one"], 1, "dispatched", pr_number=21))
    await reading(factory_store, one=[listed(1), listed(2, LABEL)])
    await linked(factory_store, {1: [], 2: [blocker(1)]})

    result = await chain_of(factory_store, ids.campaign)

    assert numbers(result) == [1, 2] and result.links_read_at == (START + timedelta(days=2)).replace(
        tzinfo=timezone.utc)  # the chain says how old its links are
    github_down.assert_not_called()


async def test_pull_is_the_delivering_or_the_open_one(factory_store):
    ids = await campaign_team(factory_store, "one")
    scope, at = ids.scopes["one"], START + timedelta(hours=2)
    await add(factory_store, work(scope, 1, "merged", pr_number=11), work(scope, 2, "dispatched", pr_number=22),
              work(scope, 3, "merged", pr_number=33, auto_merged_at=at), work(scope, 4))
    await merged(factory_store, scope, 1, 11, at)
    async with factory_store.maker() as db:  # a later pull request of the same item, still open
        item = await db.scalar(select(GithubWorkItem).where(
            GithubWorkItem.scope_id == scope, GithubWorkItem.issue_number == 1))
        item.pr_number = 12
        await db.commit()
    await reading(factory_store, one=[listed(number) for number in (1, 2, 3, 4)])

    result = await chain_of(factory_store, ids.campaign)

    assert result.pulls == {1: Pull(11, "merged"), 2: Pull(22, "open"), 3: Pull(33, "merged")}


@pytest.mark.parametrize("proof", ["escalation", "ledger"])
async def test_closed_unmerged_pull_is_absent(factory_store, proof):
    ids = await campaign_team(factory_store, "one")
    reason = "pr_closed_unmerged" if proof == "escalation" else None
    await add(factory_store, work(ids.scopes["one"], 1, "escalated", pr_number=5, escalation_reason=reason))
    if proof == "ledger":
        async with factory_store.maker() as db:
            item = await db.scalar(select(GithubWorkItem.id).where(GithubWorkItem.scope_id == ids.scopes["one"]))
            await audit.record_delivery_fact(
                db, item_id=item, delivery_outcome="closed_without_delivery", completion_kind="pr_closed_unmerged",
                fact_source="github_pull_request_closed_unmerged", fact_time=None, artifact="acme/one/pull/5")
            await db.commit()
    await reading(factory_store, one=[listed(1)])

    assert (await chain_of(factory_store, ids.campaign)).pulls == {}


async def test_team_that_is_off_has_decisions(factory_store):
    ids = await campaign_team(factory_store, "one")
    await change(factory_store, AgentTeamPreset, ids.team, autonomy_enabled=False)
    await reading(factory_store, one=[listed(1, closed="completed"), listed(2, LABEL)])
    await linked(factory_store, {1: [], 2: [blocker(1, COMPLETED)]})  # by the links alone, nothing holds #2
    await shown(factory_store, ids.scopes["one"], decided(2, blocker(1, COMPLETED), facts={1: ELSEWHERE}))

    result = await chain_of(factory_store, ids.campaign)

    assert states(result)[2] == {"blocked"}
    assert (ids.scopes["one"], 2) in result.dependencies.decisions


@pytest.mark.parametrize("unknown, problem", [
    ("no decision", "links_unread"), ("links unread", "links_unread"), ("links incomplete", "blocker_unknown")])
async def test_unknown_dependencies_are_never_ready(factory_store, unknown, problem):
    ids = await campaign_team(factory_store, "one")
    await reading(factory_store, one=[listed(1, LABEL)])
    if unknown != "links unread":
        await linked(factory_store, {1: []}, complete=unknown != "links incomplete")
    if unknown != "no decision":
        await shown(factory_store, ids.scopes["one"], decided(1))

    result = await chain_of(factory_store, ids.campaign)

    assert states(result) == {1: {"blocked"}}
    assert [(found.reason, found.numbers) for found in result.chain.problems] == [(problem, (1,))]


async def test_queued_work_is_ready_only_with_its_label_and_before_its_start(factory_store):
    ids = await campaign_team(factory_store, "one")
    scope, started = ids.scopes["one"], START + timedelta(hours=2)
    waiting = {"kind": "waiting", "dependency_issue_number": 9}
    await add(factory_store, *(work(scope, number) for number in (1, 2, 3)), work(scope, 4, first_brief_at=started),
              work(scope, 5, attention_disposition=waiting),
              work(scope, 6, "cancelled", first_brief_at=started))  # withdrawn: it is not started work
    await reading(factory_store, one=[
        listed(1, LABEL), listed(2), listed(3), listed(4, LABEL), listed(5, LABEL), listed(6, LABEL)])
    await linked(factory_store, {number: [] for number in (1, 2, 4, 5, 6)} | {3: [blocker(1)]})
    await shown(factory_store, scope, *(decided(number) for number in (1, 2, 4, 5, 6)), decided(3, blocker(1)))

    result = await chain_of(factory_store, ids.campaign)

    assert states(result) == {
        1: {"ready"}, 2: {"label_missing"}, 3: {"label_missing", "blocked"}, 4: {"under_way"}, 5: {"blocked"},
        6: {"ready"}}


async def test_reopened_delivered_blocker_needs_attention(factory_store):
    ids = await campaign_team(factory_store, "one")
    await add(factory_store, work(ids.scopes["one"], 1, "merged", auto_merged_at=START + timedelta(hours=2)))
    await reading(factory_store, one=[listed(1, reason="reopened"), listed(2, LABEL)])
    await linked(factory_store, {1: [], 2: [blocker(1, REOPENED)]})

    result = await chain_of(factory_store, ids.campaign)

    assert states(result) == {1: {"delivered", "needs_attention"}, 2: {"blocked"}}
    assert result.chain.stations[0].state == "needs_attention"
    assert (result.chain.longest.numbers, result.chain.longest.length) == ((2,), 1)


async def test_chain_and_work_page_agree_on_states(client, factory_store):
    ids = await campaign_team(factory_store, "one")
    scope, at = ids.scopes["one"], START + timedelta(hours=2)
    async with factory_store.maker() as db:
        slot = AgentTeamSlot(preset_id=ids.team, position=0, display_name="Builder Two", provider="codex-cli",
                             repo_id="fixture", repo_name="one", repo_path="/fake", area_labels=["area:ui"])
        db.add(slot)
        await db.commit()
    await add(factory_store, work(scope, 1, "merged", auto_merged_at=at),
              work(scope, 3, "dispatched", owner_slot_id=slot.id), work(scope, 4, "escalated"),
              work(scope, 5, **held(decided(5, blocker(3)))))
    await reading(factory_store, one=[
        listed(1, closed="completed"), listed(2, closed="completed"), listed(3, LABEL, "area:ui"), listed(4, LABEL),
        listed(5, LABEL), listed(6, LABEL), listed(7), listed(8, closed="not_planned")])
    await linked(factory_store, {number: [] for number in (1, 2, 3, 4, 6, 7)} | {5: [blocker(3)]})
    await shown(factory_store, scope, decided(6), decided(7))

    result = await chain_of(factory_store, ids.campaign)

    assert states(result) == {
        1: {"delivered"}, 2: {"delivered"}, 3: {"under_way"}, 4: {"needs_attention"}, 5: {"blocked"},
        6: {"ready"}, 7: {"label_missing"}}
    stations = {station.issue.key[1]: station for station in result.chain.stations}
    assert [stations[number].issue.delivery_note for number in (1, 2)] == [None, "closed_without_delivery"]
    assert (stations[3].issue.owner, stations[3].lane, result.chain.lanes) == ("Builder", "area:ui",
                                                                               ("area:ui", "Other"))
    assert stations[5].waits_for == (3,)
    campaign = (await page(client, ids))["campaign"]
    assert campaign["counts"] == {
        "done": 1, "under_way": 1, "attention": 1, "held_or_queued": 1, "not_started": 2, "total": 6}
    assert sorted(issue["issue_number"] for issue in campaign["not_started"]) == [6, 7]
    assert result.dependencies.of_item(result.items[5]).state == "held"


async def test_finished_campaign_is_read_at_its_end(factory_store):
    ids = await campaign_team(factory_store, "one")
    scope = ids.scopes["one"]
    await add(factory_store, work(scope, 1, "merged", auto_merged_at=START + timedelta(hours=2)),
              work(scope, 2, "merged", auto_merged_at=END + timedelta(hours=1)))
    await reading(factory_store, one=[listed(1), listed(2)])
    await change(factory_store, Campaign, ids.campaign, status="finished", finished_at=END)

    result = await chain_of(factory_store, ids.campaign)

    assert result.status == "finished"
    assert states(result) == {1: {"delivered"}, 2: {"under_way"}}


async def test_scope_of_another_team(factory_store):
    ids = await campaign_team(factory_store, "one")
    async with factory_store.maker() as db:
        team = AgentTeamPreset(name="Other")
        db.add(team)
        await db.flush()
        other = TeamGithubScope(preset_id=team.id, repo_owner="acme", repo_name="other", repo_path="/fake")
        db.add(other)
        await db.commit()

    async def refusal(campaign_id, scope_id=None):
        with pytest.raises(FactoryReadError) as refused:
            await chain_of(factory_store, campaign_id, scope_id)
        return refused.value.code, refused.value.status

    assert await refusal(ids.campaign, other.id) == ("invalid_filter", 422)
    assert await refusal(ids.campaign + 100) == ("resource_not_found", 404)
    async with factory_store.maker() as db:  # the team is retired
        key = await db.scalar(select(FactoryContextKey).where(
            FactoryContextKey.key_kind == "team", FactoryContextKey.numeric_id == ids.team))
        key.retired_at = datetime.utcnow()
        await db.commit()
    assert await refusal(ids.campaign) == ("resource_not_found", 404)
