"""The chain of a campaign: read from the database for all readers (#2713), and served to each reader (#3123)."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select

from app.config import settings

from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, Campaign, DependencyDisplayDecision, FactoryContextKey, GithubWorkItem,
    TeamGithubScope,
)
from app.services import campaign_chain_service, shared_read_cache
from app.services import factory_audit_service as audit
from app.services.campaign_chain_service import Pull, read_chain
from app.services.dependency_projection import HIDDEN_TEXT
from app.services.dependency_rules import BaseTarget, to_json
from app.services.factory_projection_service import FactoryReadError
from app.services.issue_links_service import Blocker, IssueLinks, store_links
from tests.agent_teams.test_agent_team_campaign import store_readings
from tests.agent_teams.test_dependency_rules import COMPLETED, ELSEWHERE, NOT_PLANNED, OPEN, REOPENED, issue, judge
from tests.auth_clients import agent, anonymous, member
from tests.factory.test_factory_projection_reasons import (  # noqa: F401  (two teams, one with a private repository)
    acting_for, decision, names_number, secrets_named, with_secrets, world,
)
from tests.factory.test_work_campaign_count import (  # noqa: F401  (fixtures and helpers of the Work page tests)
    END, START, add, campaign_team, change, client, github_down, page, read, work,
)
from tests.users.test_users_api import refusal

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

LABEL = "albiex-synth-city-ready"
CHAIN = "/api/v1/factory/campaigns/{}/chain"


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


async def test_never_calls_github(client, factory_store, github_down):
    ids = await campaign_team(factory_store, "one")
    await add(factory_store, work(ids.scopes["one"], 1, "dispatched", pr_number=21))
    await reading(factory_store, one=[listed(1), listed(2, LABEL)])
    await linked(factory_store, {1: [], 2: [blocker(1)]})

    result = await chain_of(factory_store, ids.campaign)

    assert numbers(result) == [1, 2] and result.links_read_at == (START + timedelta(days=2)).replace(
        tzinfo=timezone.utc)  # the chain says how old its links are
    assert (await client.get(CHAIN.format(ids.campaign))).status_code == 200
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
        listed(1, LABEL.upper()), listed(2), listed(3), listed(4, LABEL), listed(5, LABEL), listed(6, LABEL)])
    await linked(factory_store, {number: [] for number in (1, 2, 4, 5, 6)} | {3: [blocker(1)]})
    await shown(factory_store, scope, *(decided(number) for number in (1, 2, 4, 5, 6)), decided(3, blocker(1)))

    result = await chain_of(factory_store, ids.campaign)

    assert states(result) == {
        1: {"ready"}, 2: {"label_missing"}, 3: {"label_missing", "blocked"}, 4: {"under_way"}, 5: {"blocked"},
        6: {"ready"}}


async def test_another_factorys_blocker_stays_in_the_chain(client, factory_store):
    ids = await campaign_team(factory_store, "one")
    await change(factory_store, TeamGithubScope, ids.scopes["one"], other_ready_labels=["their-ready"])
    await reading(factory_store, one=[
        listed(1, "their-ready"), listed(2, LABEL), listed(3, "their-ready", closed="completed")])
    await linked(factory_store, {1: [], 2: [blocker(1)]})

    result = await chain_of(factory_store, ids.campaign)

    assert states(result) == {1: {"with_another_factory"}, 2: {"blocked"}, 3: {"delivered"}}
    assert [station.issue.delivery_note for station in result.chain.stations] == [None, None, None]

    response = await client.get(CHAIN.format(ids.campaign))
    assert response.status_code == 200, response.text
    answer = response.json()
    assert {station["issue_number"]: station["state"] for station in answer["stations"]} == {
        1: "with_another_factory", 2: "blocked", 3: "delivered"}
    assert {station["issue_number"]: station["waits_for"] for station in answer["stations"]}[2] == [1]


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


async def test_the_route_gives_the_chain(client, factory_store):
    ids = await campaign_team(factory_store, "one", "two")
    scope, url = ids.scopes["one"], CHAIN.format(ids.campaign)
    await add(factory_store, work(scope, 1, "merged", pr_number=11, auto_merged_at=START + timedelta(hours=2)),
              work(scope, 2, "dispatched", pr_number=22))
    await reading(factory_store, one=[listed(1, closed="completed"), *(listed(n, LABEL) for n in range(2, 7))],
                  two=[])
    await linked(factory_store, {1: [], 2: [blocker(1, COMPLETED)], 3: [blocker(4)], 4: [blocker(3)],
                                 5: [blocker(4)], 6: [blocker(2)]})

    choice = (await client.get(url)).json()
    body = (await client.get(url, params={"scope_id": scope})).json()

    assert choice["repositories"] == [{"scope_id": each, "repository": f"acme/{name}"}
                                      for name, each in ids.scopes.items()]
    assert (choice["scope_id"], choice["stations"], choice["lanes"], choice["longest"]) == (
        None, [], [], {"issue_numbers": [], "length": 0, "incomplete": False})
    assert body["campaign"] == {"id": ids.campaign, "selector": "milestone:current", "status": "active"}
    assert (body["scope_id"], body["lanes"], body["outside"]) == (scope, ["Other"], [])
    work_item_id = body["stations"][1].pop("work_item_id")
    assert work_item_id > 0 and body["stations"][1] == {
        "issue_number": 2, "title": "Issue 2", "url": "https://github.com/acme/one/issues/2", "column": 1,
        "lane": "Other", "row": 0, "state": "under_way", "states": ["under_way"], "owner": None,
        "pull": {"number": 22, "url": "https://github.com/acme/one/pull/22", "state": "open"},
        "waits_for": [], "outside": []}
    assert body["links"] == [{"from": 1, "to": 2, "longest": False}, {"from": 2, "to": 6, "longest": True}]
    assert body["longest"] == {"issue_numbers": [2, 6], "length": 2, "incomplete": True}
    assert body["problems"][0] == {"reason": "cycle", "text": "#3 and #4 wait for each other", "issue_numbers": [3, 4]}
    assert [(row["issue_number"], row["problem"]) for row in body["unplaced"]] == [(3, 0), (4, 0), (5, 0)]
    assert body["unplaced"][0]["url"] == "https://github.com/acme/one/issues/3"


async def test_hidden_outside_blocker(world, monkeypatch):
    """The raw answer names no issue of a repository that the reader may not see: not in an id, a text or a list."""
    gone = Blocker("o/other", 8, 2468, "hidden name", *NOT_PLANNED)  # sorts before #4321 by number
    await with_secrets(world)
    await add(world.store, work(world.scope, 3, **held(decision(3, gone, issue(OPEN)))))
    await read(world.store, at=START + timedelta(days=2), r=[1, 2, 3])
    monkeypatch.setattr(settings, "signin_required", True)
    pane = acting_for(monkeypatch, world.team)

    async with anonymous(world.app) as supervisor:
        answer = await supervisor.get(CHAIN.format(world.campaign), headers=pane)

    assert answer.status_code == 200, answer.text
    assert not any(secrets_named(answer.json()))
    assert not names_number(answer.json(), 2468) and "hidden name" not in answer.text
    body = answer.json()
    assert body["outside"] == [
        {"id": "outside-1", "hidden": False, "repository": "o/r", "issue_number": 5, "title": "issue 5",
         "url": "https://github.com/o/r/issues/5", "reason": "blocked", "holds": [3]},
        {"id": "outside-2", "hidden": True, "reason": "blocked", "holds": [1, 2]},
        {"id": "outside-3", "hidden": True, "reason": "blocker_cancelled", "holds": [3]}]
    stations = {station["issue_number"]: station for station in body["stations"]}
    assert [stations[number]["outside"] for number in (1, 3)] == [["outside-2"], ["outside-1", "outside-3"]]
    assert stations[1]["dependencies"]["text"] == HIDDEN_TEXT
    cancelled, = [found for found in body["problems"] if found["reason"] == "blocker_cancelled"]
    assert cancelled == {"reason": "blocker_cancelled", "text": HIDDEN_TEXT, "issue_numbers": [3],
                         "blocker": {"reason": "blocker_cancelled", "text": HIDDEN_TEXT, "hidden": True}}


@pytest.mark.parametrize("full_first", [True, False], ids=["full-first", "limited-first"])
async def test_two_readers_in_both_orders(world, monkeypatch, full_first):
    """One cached reading serves both, and each gets only its own view of it."""
    await with_secrets(world)
    monkeypatch.setattr(shared_read_cache, "READ_TTL_SECONDS", 600)
    monkeypatch.setattr(settings, "signin_required", True)
    reads = AsyncMock(wraps=campaign_chain_service.read_chain)
    monkeypatch.setattr(campaign_chain_service, "read_chain", reads)
    pane = acting_for(monkeypatch, world.team)

    async with world.store.maker() as db, member(world.app, db) as full, anonymous(world.app) as limited:
        for caller in ((full, limited) if full_first else (limited, full)) * 2:
            answer = await caller.get(CHAIN.format(world.campaign), headers=pane if caller is limited else {})
            assert answer.status_code == 200, answer.text
            assert secrets_named(answer.json()) == [caller is full] * 3
            assert answer.json()["outside"][0]["hidden"] is (caller is limited)
    assert reads.await_count == 1


async def test_authority(world, monkeypatch):
    await with_secrets(world)
    monkeypatch.setattr(shared_read_cache, "READ_TTL_SECONDS", 600)
    monkeypatch.setattr(settings, "signin_required", True)
    url = CHAIN.format(world.campaign)

    async with world.store.maker() as db, world.store.maker() as other, member(world.app, db) as user, anonymous(
            world.app) as nobody, agent(world.app, other, slot_id=world.slot) as mate:
        assert (await user.get(url)).status_code == 200  # the reading is in the cache now
        assert refusal(await nobody.get(url)) == (401, "signin_required")
        assert (await mate.get(url)).status_code == 401
        pane = acting_for(monkeypatch, world.other_team)
        assert refusal(await nobody.get(url, headers=pane)) == (403, "supervisor_team_not_acting")


async def test_route_refusals(world, monkeypatch):
    """404 and 422, also while the reading of the campaign is in the cache."""
    await with_secrets(world)
    monkeypatch.setattr(shared_read_cache, "READ_TTL_SECONDS", 600)
    url, chosen = CHAIN.format(world.campaign), {"scope_id": world.scope}

    async with world.store.maker() as db, member(world.app, db) as user:
        assert (await user.get(url, params=chosen)).status_code == 200
        assert refusal(await user.get(url, params={"scope_id": world.other})) == (422, "invalid_filter")
        assert refusal(await user.get(url, params={"scope_id": 0})) == (422, "invalid_filter")
        assert refusal(await user.get(CHAIN.format(world.campaign + 100))) == (404, "resource_not_found")
        assert refusal(await user.get(CHAIN.format(2**63))) == (422, "invalid_filter")

        await change(world.store, TeamGithubScope, world.scope, preset_id=world.other_team)  # it moved away
        assert refusal(await user.get(url, params=chosen)) == (422, "invalid_filter")
        await change(world.store, TeamGithubScope, world.scope, preset_id=world.team)
        async with world.store.maker() as other:  # the team is retired
            key = await other.scalar(select(FactoryContextKey).where(
                FactoryContextKey.key_kind == "team", FactoryContextKey.numeric_id == world.team))
            key.retired_at = datetime.utcnow()
            await other.commit()
        assert refusal(await user.get(url, params=chosen)) == (404, "resource_not_found")
