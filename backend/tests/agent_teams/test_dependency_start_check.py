"""DP-D10a (#2699): the second reading of an issue, for the decision directly before its start.

Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
import time
from contextlib import suppress
from datetime import datetime

import httpx
import pytest
from sqlalchemy import select

from app.models.database import AgentTeamPreset, AgentTeamSlot, GithubWorkItem, TeamGithubScope
from app.services import dependency_gate
from app.services.dependency_facts import ProofRound
from app.services.dependency_gate import GateRound, check_start
from app.services.dependency_rules import BaseTarget
from app.services.github_rate_limit_service import GithubRateLimited
from app.services.ready_list_service import ReadyList
from tests.agent_teams.test_delivery_records import JANUARY
from tests.agent_teams.test_dependency_poll import AREA, HEAD_OF_BASE, ISSUES, MARK, READY, team  # noqa: F401
from tests.agent_teams.test_github_dispatch_service import (  # noqa: F401 - the fixtures
    host_has_enough_memory, no_discovered_panes,
)
from tests.agent_teams.test_repository_identity import store  # noqa: F401 - the fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

ISSUE, DESIGN = f"{ISSUES}/1", "albiex-synth-city-design"
TARGET = BaseTarget("Acme/App", 1, "main", "e" * 40)


@pytest.fixture
def check(team):  # noqa: F811
    """Add item 1 with ``item``, and check its start for the builder. GitHub gives the issue with ``fields``."""
    async def run(*, blockers=(), labels=(READY, AREA), method="label", item=None, **fields):
        await team.add(1, **(item or {}))
        team.github.listed = {1: list(blockers)}
        team.github.changes[1] = {"labels": [{"name": name} for name in labels], **fields}
        before = await team.seen()
        async with team.store() as db:
            team.github.db = db
            scope = await db.get(TeamGithubScope, team.ids.scope)
            slots = (await db.scalars(select(AgentTeamSlot).order_by(AgentTeamSlot.position))).all()
            row = await db.scalar(select(GithubWorkItem).where(GithubWorkItem.issue_number == 1))
            found = await check_start(
                db, scope, GateRound(ReadyList({}, {}, frozenset(), JANUARY), TARGET, team.github.client), row, owner_slot_id=team.ids.builder,
                routing_method=method, slots=slots, leader_slot_id=team.ids.leader)
        assert await team.seen() == before  # it decides, and the dispatcher writes
        return found

    return run


async def other_team(team, title):  # noqa: F811
    async with team.store.begin() as db:
        preset = AgentTeamPreset(name="Other", backlog_milestone=title)
        db.add(preset)
        await db.flush()
        db.add(TeamGithubScope(preset_id=preset.id, repo_owner="acme", repo_name="app", repo_path="/fixture"))
        return preset.id


def reason(found):
    return found.evaluation.hold and found.evaluation.hold.reason


def limited():
    return httpx.Response(403, json={}, headers={
        "x-ratelimit-limit": "5000", "x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(time.time()) + 600)})


async def test_graphql_limited_item_without_links_starts(team, check):  # noqa: F811
    """One request. The result has all that the claim, the workspace and the brief need."""
    team.github.links_failure, before = limited(), datetime.utcnow()

    found = await check(body="New text", labels=(READY, AREA, "difficulty:low"))

    assert team.github.sent == [ISSUE]
    assert (found.outcome, found.issue["body"], found.evaluation.target) == ("start", "New text", TARGET)
    assert before <= found.read_at == found.evaluation.observed_at
    route = found.route
    assert (route.issue_type, route.difficulty, route.milestone) == ("code", "low", None)
    assert (route.teams, route.lane, route.owner_slot_id) == ({team.ids.preset}, {team.ids.builder}, team.ids.builder)


@pytest.mark.parametrize("failure, held", [(None, "blocked"), (limited, "links_unread")], ids=["read", "limited"])
async def test_link_added_after_the_poll_holds(team, check, failure, held):  # noqa: F811
    team.github.links_failure = failure and failure()

    found = await check(blockers=[team.blocker(40)])

    assert (found.outcome, reason(found), team.github.sent) == ("held", held, [ISSUE, "/graphql"])


async def test_done_blocker_does_not_hold(team, check):  # noqa: F811
    found = await check(blockers=[team.blocker(40, "CLOSED", "COMPLETED")])
    assert (found.outcome, [result.rule for result in found.evaluation.results]) == ("start", ["4"])


async def test_facts_that_cannot_be_loaded_hold(team, check, monkeypatch, caplog):  # noqa: F811
    async def load_facts(*_args):
        raise KeyError("private text")
    monkeypatch.setattr(dependency_gate, "load_facts", load_facts)

    found = await check(blockers=[team.blocker(40, "CLOSED", "COMPLETED")])

    assert (found.outcome, reason(found)) == ("held", "links_unread") and "private text" not in caplog.text


async def test_label_removed_after_the_poll_withdraws(check):
    assert (await check(labels=(AREA,))).outcome == "withdraw"


async def test_issue_closed_after_the_poll_withdraws(check):
    assert (await check(state="closed")).outcome == "withdraw"


@pytest.mark.parametrize("own, others", [("v1", 1), (None, 1), (None, 2), ("v2", 1)],
                         ids=["milestone", "fallback", "fallback-two-destinations", "one-milestone-for-two-teams"])
async def test_issue_moved_to_another_team_does_not_start(team, check, own, others):  # noqa: F811
    await team.change(AgentTeamPreset, team.ids.preset, backlog_milestone=own)
    teams = {await other_team(team, "v2") for _ in range(others)} | ({team.ids.preset} if own == "v2" else set())

    found = await check(milestone={"number": 2, "title": "v2"})

    assert (found.outcome, found.route.teams, found.route.milestone) == ("rerouted", teams, "v2")


async def test_design_label_after_the_choice_is_rerouted(check):
    found = await check(labels=(READY, AREA, DESIGN))
    assert (found.outcome, found.route.issue_type) == ("rerouted", "design")


@pytest.mark.parametrize("method, labels", [("label", (READY, AREA)), ("classified", (READY,))])
async def test_harder_issue_than_the_builder_allows_is_rerouted(team, check, method, labels):  # noqa: F811
    await team.change(AgentTeamSlot, team.ids.builder, capability_tier="medium")
    assert (await check(labels=(*labels, "difficulty:high"), method=method)).outcome == "rerouted"


@pytest.mark.parametrize("labels, method, outcome", [
    ((READY, "area:web"), "label", "rerouted"), ((READY, "area:web"), "classified", "rerouted"),
    ((READY,), "label", "rerouted"), ((READY,), "classified", "start"),
    ((READY, "area:web"), "operator_resume", "start"), ((READY,), "reassigned", "start"),
])
async def test_changed_area_label(team, check, labels, method, outcome):  # noqa: F811
    """A builder that no area label chose needs none, but one that a label names now comes first.

    Neither takes the item away from a builder that a person chose.
    """
    async with team.store.begin() as db:
        db.add(AgentTeamSlot(preset_id=team.ids.preset, position=2, display_name="Other", provider="codex-cli",
                             repo_id="app", repo_path="/fixture", repo_name="app", area_labels=["area:web"]))
    assert (await check(labels=labels, method=method)).outcome == outcome


@pytest.mark.parametrize("answer", [httpx.Response(502), httpx.Response(404), {"title": ""},
                                    {"updated_at": "2025-01-01T00:00:00Z"}],
                         ids=["failed", "not-found", "malformed", "older-than-the-item"])
async def test_unreadable_issue(team, check, answer):  # noqa: F811
    if isinstance(answer, httpx.Response):
        team.github.answers[ISSUE], answer = answer, {}
    found = await check(**answer)
    assert (found.outcome, found.evaluation, found.issue, found.route) == ("unreadable", None, None, None)


@pytest.mark.parametrize("request_of", ["the-issue", "a-proof"])
async def test_rest_limit_raises(team, check, monkeypatch, request_of):  # noqa: F811
    """``prove`` does not raise the limit itself. The item must not be held for it."""
    async def prove(_db, client, *_args, **_options):
        with suppress(GithubRateLimited):
            await client.get_ref("Acme", "App", "main", token=None)
        return ProofRound()

    monkeypatch.setattr(dependency_gate, "prove", prove)
    team.github.answers[ISSUE if request_of == "the-issue" else HEAD_OF_BASE] = httpx.Response(
        429, headers={"retry-after": "60"}, json={})

    with pytest.raises(GithubRateLimited):
        await check(blockers=[team.blocker(40)])
    assert request_of == "the-issue" or team.github.sent[-1] == HEAD_OF_BASE


@pytest.mark.parametrize("started", [None, JANUARY], ids=["unstarted", "started"])
@pytest.mark.parametrize("marked, held", [
    ({"state": "closed", "state_reason": "completed"}, None), ({"state_reason": None}, "blocked"),
    ({}, "links_unread"), (None, "links_unread"),
], ids=["done", "open-again", "malformed", "unreadable"])
async def test_marked_issue_is_read_again(team, check, started, marked, held):  # noqa: F811
    """A mark also holds an item that has started."""
    team.github.answers[f"{ISSUES}/5"] = httpx.Response(502) if marked is None else {**team.github.issue(5), **marked}

    found = await check(item={"attention_disposition": MARK, "first_brief_at": started})

    assert (found.outcome, reason(found)) == ("held" if held else "start", held)
    assert found.evaluation.mark_event_id == MARK["audit_event_id"]


@pytest.mark.parametrize("change, outcome", [
    ({"blockers": [40]}, "start"), ({"labels": (READY, DESIGN, "difficulty:high")}, "start"),
    ({"state": "closed"}, "start"), ({"labels": (AREA,)}, "withdraw"),
    ({"milestone": {"number": 2, "title": "v2"}}, "rerouted"),
], ids=["link", "choice", "closed", "label", "team"])
async def test_started_item_checks_only_label_team_and_mark(team, check, change, outcome):  # noqa: F811
    await team.change(AgentTeamSlot, team.ids.builder, capability_tier="medium")
    await other_team(team, "v2")
    change = {**change, "blockers": [team.blocker(number) for number in change.get("blockers", ())]}

    assert (await check(item={"first_brief_at": JANUARY}, **change)).outcome == outcome
