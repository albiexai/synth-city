"""DP-D10a (#2699): the second reading of an issue, for the decision directly before its start.

The last part has the choice of a builder too: the dispatcher and this check must always agree on it (#3503).

Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
import time
from contextlib import suppress
from datetime import datetime

import httpx
import pytest
from sqlalchemy import select

from app.models.database import AgentTeamPreset, AgentTeamSlot, GithubWorkItem, TeamGithubScope
from app.models.schemas import TeamGithubScopeUpdate
from app.services import dependency_gate
from app.services.dependency_facts import ProofRound
from app.services.dependency_gate import GateRound, check_start
from app.services.dependency_rules import BaseTarget
from app.services.github_dispatch_service import builders_for, github_dispatch_service, reviewer_roles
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
    async def run(*, blockers=(), labels=(READY, AREA), method="label", item=None, add=True, **fields):
        if add:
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


async def test_the_start_check_holds_when_a_page_fails_after_the_poll_passed(team, check):  # noqa: F811
    """#3220: no reading is kept, so an earlier one that found nothing cannot release the item."""
    done = [team.blocker(40, "CLOSED", "COMPLETED")]
    await team.add(1)
    team.github.listed = {1: done}
    async with team.store() as db:
        scope = await db.get(TeamGithubScope, team.ids.scope)
        ready, links = await team.github.read(db, scope)
        await team.github.gate.evaluate_scope(db, scope, team.github.client, ready, links)
    assert (await team.seen())[1].dependency_hold is None  # the poll has passed it
    team.github.closing_failure = httpx.Response(502)

    found = await check(blockers=done, add=False)

    result, = found.evaluation.results
    assert (found.outcome, result.reason, result.unproven) == ("held", "merge_unproven", "unreadable")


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


# --- #3503: a team without area labels and expertise texts --------------------------------------------------------

NOBODY = (None, "no_eligible_owner")
TOO_HARD = (None, "difficulty_above_tier")


async def add_slot(team, position, name, **values):  # noqa: F811
    async with team.store.begin() as db:
        slot = AgentTeamSlot(**{**dict(
            preset_id=team.ids.preset, position=position, display_name=name, provider="codex-cli", repo_id="app",
            repo_path="/fixture", repo_name="app"), **values})
        db.add(slot)
        await db.flush()
        return slot.id


async def route(team, *labels, classify=None):  # noqa: F811
    """What the dispatcher chooses for a new issue with these labels."""
    async with team.store() as db:
        slots = (await db.scalars(select(AgentTeamSlot).order_by(AgentTeamSlot.position))).all()
        scope = await db.get(TeamGithubScope, team.ids.scope)
        item = GithubWorkItem(scope_id=scope.id, issue_number=900, issue_title="New", issue_url="u",
                              github_updated_at=JANUARY, dispatch_status="pending")
        db.add(item)
        await db.flush()
        chosen = await github_dispatch_service.route_item(
            db, item, slots, [READY, *labels], classify=classify, leader_slot_id=team.ids.leader,
            reviewers=reviewer_roles(scope))
        await db.rollback()
    return chosen


async def poll_issue(team, *labels):  # noqa: F811
    """The item of issue 1 after a poll."""
    team.github.changes[1] = {"labels": [{"name": name} for name in (READY, *labels)]}
    team.github.listed = {1: []}
    return (await team.poll())[1]


@pytest.fixture
def unlabelled(team):  # noqa: F811
    """The builder of the team has neither an area label nor an expertise text."""
    async def change(**values):
        await team.change(AgentTeamSlot, team.ids.builder, **{"area_labels": None, **values})
    return change


@pytest.mark.parametrize("empty", [{"area_labels": None}, {"area_labels": [], "expertise": ""}], ids=["none", "empty"])
async def test_one_builder_takes_an_issue_without_a_label(team, unlabelled, empty):  # noqa: F811
    await unlabelled(**empty)

    row = await poll_issue(team)

    assert (row.dispatch_status, row.owner_slot_id, row.routing_method) == (
        "dispatched", team.ids.builder, "no_area_labels")
    assert row.status_note == (f"Routed to Builder (slot {team.ids.builder}), the first available builder. "
                               "The team has no area labels.")


async def test_of_two_builders_the_first_free_one_is_chosen(team, unlabelled):  # noqa: F811
    await unlabelled()
    second = await add_slot(team, 2, "Second")
    assert await route(team) == (team.ids.builder, "no_area_labels")

    await team.add(50, owner_slot_id=team.ids.builder, dispatch_status="dispatched")
    assert await route(team) == (second, "no_area_labels")

    await team.add(51, owner_slot_id=second, dispatch_status="dispatched")
    assert await route(team) == (team.ids.builder, "no_area_labels")  # it waits for the first one, as with a label


async def test_the_difficulty_rule_stays(team, unlabelled):  # noqa: F811
    await unlabelled(capability_tier="low")
    assert await route(team, "difficulty:high") == TOO_HARD

    high = await add_slot(team, 2, "High", capability_tier="high")
    assert await route(team, "difficulty:high") == (high, "no_area_labels")
    assert await route(team, "difficulty:low") == (team.ids.builder, "no_area_labels")


@pytest.mark.parametrize("role", ["coordinator", " Coordinator "])
async def test_a_leader_and_a_coordinator_never_take_an_issue(team, unlabelled, role):  # noqa: F811
    await unlabelled(role=role)
    assert await route(team) == NOBODY


@pytest.mark.parametrize("role, configured", [
    ("verifier", None), (" Verifier ", None), ("reviewer", None), ("design-verifier", None),
    ("verifier", ["security"]), ("Security", ["Security"]), ("Évaluation", ["Évaluation"]),
    (" évaluation ", ["évaluation"])])
async def test_a_reviewer_never_takes_an_issue_only_because_labels_are_missing(
        team, unlabelled, role, configured):  # noqa: F811
    """Guided setup adds a verifier without labels. The owner of an item cannot accept its head.

    The settings store a configured role in their own form: only the letters A to Z become small.
    """
    await unlabelled()
    stored = TeamGithubScopeUpdate(verifier_roles=configured).verifier_roles
    await team.change(TeamGithubScope, team.ids.scope, verifier_roles=stored)
    await add_slot(team, 0, "Checker", role=role)
    assert await route(team) == (team.ids.builder, "no_area_labels")

    await team.change(AgentTeamSlot, team.ids.builder, enabled=False)
    assert await route(team) == NOBODY


async def test_one_configured_builder_keeps_the_old_rule_for_the_whole_team(team):  # noqa: F811
    """The builder has an area label, the second one has none. A reviewer with a label takes its issues, as before."""
    second = await add_slot(team, 2, "Second")
    checker = await add_slot(team, 3, "Checker", role="verifier", area_labels=["area:check"])
    assert await route(team) == NOBODY
    assert await route(team, "area:other") == NOBODY
    assert await route(team, AREA) == (team.ids.builder, "label")
    assert await route(team, "area:check") == (checker, "label")

    await team.change(AgentTeamSlot, checker, enabled=False)
    await team.change(AgentTeamSlot, team.ids.builder, enabled=False)
    assert await route(team) == (second, "no_area_labels")  # a disabled builder with a label does not count


@pytest.mark.parametrize("role", [None, "verifier"])
async def test_an_expertise_text_keeps_the_old_rule(team, unlabelled, role):  # noqa: F811
    await unlabelled()
    expert = await add_slot(team, 2, "Expert", expertise="API", role=role)
    asked = []

    async def classify(_item, offered):
        asked.append([slot.id for slot in offered])
        return expert

    assert await route(team) == NOBODY
    assert await route(team, classify=classify) == (expert, "classified")
    assert asked == [[expert]]


@pytest.mark.parametrize("leader", ["missing", "disabled"])
async def test_without_an_enabled_leader_no_builder_is_named(team, unlabelled, leader):  # noqa: F811
    await unlabelled()
    if leader == "disabled":
        await team.change(AgentTeamSlot, team.ids.leader, enabled=False)
    async with team.store() as db:
        slots = (await db.scalars(select(AgentTeamSlot))).all()
        scope = await db.get(TeamGithubScope, team.ids.scope)
        named = builders_for(slots, (), None, team.ids.leader if leader == "disabled" else None, reviewer_roles(scope))
    assert named[2] == []


# The dependency gate reads the issue and the rule again before the start.

@pytest.mark.parametrize("builder, labels, outcome", [
    ({}, (), "start"), ({}, ("area:any",), "start"), ({"capability_tier": "low"}, ("difficulty:high",), "rerouted"),
    ({"role": "verifier"}, (), "rerouted"), ({"role": "security"}, (), "rerouted"),
    ({"role": "coordinator"}, (), "rerouted"), ({"enabled": False}, (), "rerouted"),
    ({"expertise": "API"}, (), "rerouted"), ({"area_labels": [AREA]}, (), "rerouted"),
    ({"area_labels": [AREA]}, (AREA,), "start"),
])
async def test_the_gate_accepts_the_builders_of_the_dispatcher(
        team, check, unlabelled, builder, labels, outcome):  # noqa: F811
    await team.change(TeamGithubScope, team.ids.scope, verifier_roles=["security"])
    await unlabelled(**builder)
    found = await check(labels=(READY, *labels), method="no_area_labels")
    assert found.outcome == outcome
    assert (await route(team, *labels))[0] == (team.ids.builder if outcome == "start" else None)


@pytest.mark.parametrize("change", [{"area_labels": ["area:web"]}, {"expertise": "API"}])
async def test_the_gate_routes_again_when_the_team_is_configured_meanwhile(
        team, check, unlabelled, change):  # noqa: F811
    await unlabelled()
    await add_slot(team, 2, "Second", **change)
    assert (await check(labels=(READY,), method="no_area_labels")).outcome == "rerouted"


@pytest.mark.parametrize("change", ["label", "expertise", "reviewer", "scope"])
async def test_a_change_after_the_check_stops_the_claim(team, unlabelled, monkeypatch, change):  # noqa: F811
    """The rows of a poll are read at its start. The claim reads the team again under its lock."""
    await unlabelled(role="security" if change == "scope" else None)
    second = await add_slot(team, 2, "Second")
    real = dependency_gate.check_start

    async def check_then_change(*args, **options):
        found = await real(*args, **options)
        if change == "scope":
            await team.change(TeamGithubScope, team.ids.scope, verifier_roles=["security"])
        elif change == "reviewer":
            await team.change(AgentTeamSlot, team.ids.builder, role="verifier")
        else:
            await team.change(AgentTeamSlot, second, **(
                {"area_labels": ["area:web"]} if change == "label" else {"expertise": "API"}))
        return found

    monkeypatch.setattr(dependency_gate, "check_start", check_then_change)
    row = await poll_issue(team)
    assert (row.dispatch_status, row.owner_slot_id, row.dispatch_nonce) == ("pending", None, None)

    monkeypatch.setattr(dependency_gate, "check_start", real)
    row = (await team.poll())[1]
    if change in ("label", "expertise"):
        assert (row.dispatch_status, row.pending_reason) == ("pending", "no_eligible_owner")
    else:
        assert (row.dispatch_status, row.owner_slot_id) == ("dispatched", second)


# What the item says while nobody can take it.

async def test_the_note_names_the_labels_of_the_team(team):  # noqa: F811
    await add_slot(team, 2, "Second", area_labels=[AREA, "area:web"])
    await add_slot(team, 3, "Off", area_labels=["area:off"], enabled=False)

    row = await poll_issue(team, "area:other")

    assert row.pending_reason == "no_eligible_owner"
    assert row.status_note == ("No eligible owner: the issue has none of the area labels of the team "
                               "(area:app, area:web). Add one of them to the issue.")

    await team.change(AgentTeamSlot, team.ids.builder, area_labels=[f"area:{number}" for number in range(12)])
    row = (await team.poll())[1]
    assert "area:8, area:9 and 4 more). Add one of them to the issue." in row.status_note
    assert "area:10" not in row.status_note


@pytest.mark.parametrize("change, expected", [
    ({"enabled": False}, "the team has no enabled builder"), ({"role": "verifier"}, "the team has no enabled builder"),
    ({"expertise": "API"}, "no builder has an area label"),
], ids=["disabled", "only-a-reviewer", "only-an-expertise-text"])
async def test_the_note_names_the_members_tab(team, unlabelled, change, expected):  # noqa: F811
    await unlabelled(**change)
    row = await poll_issue(team, "area:other")
    assert (row.pending_reason, row.owner_slot_id) == ("no_eligible_owner", None)
    assert row.status_note.startswith(f"No eligible owner: {expected}") and "Members tab" in row.status_note


async def test_the_note_goes_away_when_the_item_waits_for_a_builder(team, unlabelled):  # noqa: F811
    await unlabelled(enabled=False)
    assert "Members tab" in (await poll_issue(team)).status_note
    await team.add(50, owner_slot_id=team.ids.builder, dispatch_status="dispatched")
    team.github.listed[50] = []

    await unlabelled(enabled=True)
    row = (await team.poll())[1]

    assert (row.pending_reason, row.owner_slot_id, row.status_note) == ("queued_slot_busy", team.ids.builder, None)
