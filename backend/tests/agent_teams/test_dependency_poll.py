"""DP-D9b (#3034): one round of the scheduler, with and without the dependency gate.

The scheduler, the watcher, the dispatcher and the gate are the real ones; GitHub, git and the launch are not.
Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, GithubWorkItem, GithubWorkspace, OperationsFinding, TeamGithubScope,
)
from app.services import dependency_gate
from app.services.dependency_gate import GateRound
from app.services.dependency_rules import BaseTarget, from_json
from app.services.github_client import GithubClientResponseError
from app.services.github_dispatch_scheduler import GithubDispatchScheduler
from app.services.github_dispatch_service import github_dispatch_service
from app.services.github_rate_limit_service import GithubRateLimited
from app.services.github_workspace_service import github_workspace_service
from app.services.ready_list_service import ReadyList
from tests.agent_teams.test_delivery_records import JANUARY
from tests.agent_teams.test_github_dispatch_service import (  # noqa: F401 - the fixtures
    host_has_enough_memory, no_discovered_panes,
)
from tests.agent_teams.test_repository_identity import store  # noqa: F401 - the fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

READY, AREA = "albiex-synth-city-ready", "area:app"
ISSUES = "/repos/Acme/App/issues"
HEAD_OF_BASE = "/repos/Acme/App/git/ref/heads/main"
MARK = {"kind": "waiting", "audit_event_id": 7, "dependency_issue_number": 5}
RESERVED = {"dispatch_nonce": "nonce", "dispatch_attempt": 1, "dispatch_head_ref": "head", "dispatch_base_ref": "main",
            "routing_method": "label", "approval_round_count": 1}
STAGES = ["monitor_dispatched", "monitor_continuation", "verification", "monitor_recovery", "remind_held_leases"]


@pytest_asyncio.fixture
async def team(store, gated_github, monkeypatch):  # noqa: F811
    """A team with a Leader, one builder and one workspace, and rounds of the scheduler for it."""
    github, stages = gated_github, []
    monkeypatch.setattr(github_workspace_service, "revoke_push_token", AsyncMock(return_value=True))
    for name in ("monitor_dispatched", "monitor_continuation", "monitor_recovery", "remind_held_leases"):
        monkeypatch.setattr(
            github_dispatch_service, name, AsyncMock(side_effect=lambda *_, name=name: stages.append(name)))
    async with store.begin() as db:
        preset = AgentTeamPreset(name="Team", autonomy_enabled=True)
        db.add(preset)
        await db.flush()
        leader, builder = (AgentTeamSlot(
            preset_id=preset.id, position=position, display_name=name, provider="codex-cli", repo_id="app",
            repo_path="/fixture", repo_name="app", area_labels=[AREA] if position else None,
        ) for position, name in enumerate(["Leader", "Builder"]))
        scope = TeamGithubScope(preset_id=preset.id, repo_owner="Acme", repo_name="App", repo_path="/fixture",
                                base_ref="origin/main")
        db.add_all([leader, builder, scope])
        await db.flush()
        preset.leader_slot_id = leader.id
        workspace = GithubWorkspace(scope_id=scope.id, path="/nonexistent/1")
        db.add(workspace)
        await db.flush()
        ids = SimpleNamespace(preset=preset.id, leader=leader.id, builder=builder.id, scope=scope.id,
                              workspace=workspace.id)

    async def change(model, row_id, **values):
        async with store.begin() as db:
            await db.execute(update(model).where(model.id == row_id).values(id=model.id, **values))

    async def add(number, **values):
        async with store.begin() as db:
            item = GithubWorkItem(**{**dict(
                scope_id=ids.scope, issue_number=number, issue_title="Fixture", issue_type="code",
                issue_url="https://example.invalid/i", github_updated_at=JANUARY, dispatch_status="pending"), **values})
            db.add(item)
            await db.flush()
            return item.id

    async def reserve(number):
        await change(GithubWorkspace, ids.workspace, leased_at=JANUARY, lease_token="lease",
                     leased_item_id=await add(number, owner_slot_id=ids.builder, **RESERVED))

    async def seen():
        """The rows by their issue number."""
        async with store() as db:
            rows = await db.execute(select(GithubWorkItem.__table__).order_by(GithubWorkItem.id))
            return {row.issue_number: row for row in rows}

    async def launch(*_args):
        return SimpleNamespace(launch_id=None, items=[SimpleNamespace(status="created", error=None, tmux_target=None)])

    async def dispatch(ready):
        github.listed = {number: [] for number in ready.listed}
        gate_round = GateRound(ready, BaseTarget("Acme/App", 1, "main", "e" * 40), github.client)
        async with store() as db:
            scope = await db.get(TeamGithubScope, ids.scope)
            slots = (await db.scalars(select(AgentTeamSlot).order_by(AgentTeamSlot.position))).all()
            await github_dispatch_service.dispatch_pending(
                db, scope, slots, client=github.client, launcher=launch, gate_round=gate_round)
        return await seen()

    async def poll(gate=github.gate):
        github.sent.clear()
        stages.clear()
        verification = SimpleNamespace(
            process_scope=AsyncMock(side_effect=lambda *_, **__: stages.append("verification")))
        scheduler = GithubDispatchScheduler(verification=verification, **({"dependencies": gate} if gate else {}))
        async with store() as db:
            github.db = db if gate else None
            await scheduler.run_repo_once(db, "Acme", "App", client=github.client, launcher=launch)
        return await seen()

    for path in ("github_coordination_service.github_coordination_service.reconcile",
                 "github_owner_followup_service.github_owner_followup_service.poll",
                 "campaign_design_review_service.reconcile_scope"):
        monkeypatch.setattr(f"app.services.{path}", AsyncMock())
    github.changes = {number: {"labels": [{"name": READY}, {"name": AREA}]} for number in range(1, 200)}
    yield SimpleNamespace(add=add, change=change, reserve=reserve, seen=seen, poll=poll, dispatch=dispatch, ids=ids,
                          store=store, github=github, blocker=github.blocker, stages=stages)
    await github.client._http.aclose()


def reason(row):
    return row.dependency_hold and from_json(row.dependency_hold).hold.reason


def states(rows):
    return {number: row.dispatch_status for number, row in rows.items()}


async def test_without_a_gate_nothing_changes(team):
    """The first page only, no links, and one read for each pending item: an issue with an open blocker starts."""
    team.github.listed = {1: [team.blocker(40)], **{number: [] for number in range(2, 102)}}
    team.github.answers |= {f"{ISSUES}/{number}": team.github.issue(number, labels=(READY, AREA))
                            for number in range(1, 101)}

    rows = await team.poll(gate=None)

    assert team.github.sent == [ISSUES, *(f"{ISSUES}/{number}" for number in range(1, 101))]
    assert states(rows) == {1: "dispatched", **dict.fromkeys(range(2, 101), "pending")}
    assert {row.pending_reason for number, row in rows.items() if number > 1} == {"queued_slot_busy"}
    assert all(row.dependency_checked_at is None and row.dependency_hold is None for row in rows.values())


async def test_a_gated_round_reads_admits_withdraws_decides_releases_and_starts(team):
    """The held item gives its builder and workspace to the free one. Only the one that starts has a request of its own."""
    await team.reserve(1)
    await team.add(200)
    team.github.listed = {1: [team.blocker(40)], **{number: [] for number in range(2, 102)}}
    team.github.answers[f"{ISSUES}/200"] = team.github.issue(200, labels=())
    team.github.changes[2]["node_id"] = "I_2"  # so the watcher asks for its parent
    team.github.answers[f"{ISSUES}/2/parent"] = httpx.Response(404)

    rows = await team.poll()

    assert team.github.sent == [ISSUES, ISSUES, f"{ISSUES}/200", "/graphql", f"{ISSUES}/2/parent", "/repos/acme/app",
                                HEAD_OF_BASE, f"{ISSUES}/2"]
    assert (rows[1].dispatch_status, reason(rows[1]), rows[1].owner_slot_id) == ("pending", "blocked", None)
    assert (rows[2].dispatch_status, rows[2].owner_slot_id) == ("dispatched", team.ids.builder)
    assert rows[101].dispatch_status == "pending" and rows[101].dependency_checked_at
    assert rows[200].dispatch_status == "cancelled" and rows[200].milestone_replaced_at
    assert team.stages == STAGES


def _ready(team, *numbers, at=JANUARY):
    return ReadyList({number: {**team.github.issue(number), **team.github.changes[number]} for number in numbers},
                     {}, frozenset(), at)


@pytest.mark.parametrize("values, listed, status", [
    pytest.param({"dependency_checked_at": JANUARY}, [1], "dispatched", id="evaluated"),
    pytest.param({}, [1], "pending", id="never"),
    pytest.param({"dependency_checked_at": JANUARY - timedelta(seconds=1)}, [1], "pending", id="by-an-older-poll"),
    pytest.param({"dependency_checked_at": JANUARY, "dependency_hold": {"held": True}}, [1], "pending", id="held"),
    pytest.param({"dependency_checked_at": JANUARY, "dependency_hold": {"held": True}, "first_brief_at": JANUARY}, [1],
                 "dispatched", id="held-after-its-start"),
    pytest.param({"dependency_checked_at": JANUARY}, [], "pending", id="issue-not-read"),
])
async def test_item_that_was_not_evaluated_does_not_start(team, values, listed, status):
    await team.add(1, **values)

    row = (await team.dispatch(_ready(team, *listed)))[1]

    assert (row.dispatch_status, row.escalation_reason) == (status, None)


async def test_older_labels_do_not_replace_a_confirmed_difficulty(team):
    """The difficulty is confirmed after the list was read, and before the watcher has finished."""
    item = await team.add(1)
    team.github.listed = {1: [team.blocker(40, "CLOSED", "COMPLETED")]}

    async def confirm():
        await team.change(GithubWorkItem, item, issue_difficulty="low", issue_difficulty_provenance={
            "difficulty": "low", "source": "factory", "confirmed_at": datetime.utcnow().isoformat()})

    team.github.during["/graphql"] = confirm

    row = (await team.poll())[1]

    assert (row.dispatch_status, row.issue_difficulty) == ("dispatched", "low")


@pytest.mark.parametrize("failing", ["load_facts", "evaluate"])
async def test_failed_evaluation_starts_only_items_without_links_and_mark(team, monkeypatch, caplog, failing):
    """One bad item, or facts that cannot be loaded for any: neither stops the poll."""
    real = dependency_gate.evaluate

    def evaluate(issue, target, links, *args, **options):
        if args[1]:  # with the facts of the round
            raise KeyError("private text")
        return real(issue, target, links, *args, **options)

    if failing == "evaluate":
        monkeypatch.setattr(dependency_gate, "evaluate", evaluate)
    else:
        monkeypatch.setattr(dependency_gate, "load_facts", AsyncMock(side_effect=KeyError("private text")))
    await team.add(2, attention_disposition=MARK)
    team.github.answers[f"{ISSUES}/5"] = team.github.issue(5)
    team.github.listed = {1: [team.blocker(40)], 2: [], 3: []}

    rows = await team.poll()

    assert states(rows) == {1: "pending", 2: "pending", 3: "dispatched"} and "private text" not in caplog.text
    assert (reason(rows[1]), reason(rows[2]), rows[3].dependency_hold) == ("links_unread", "links_unread", None)


async def test_decision_that_cannot_be_stored_starts_nothing(team, monkeypatch, caplog):
    real = dependency_gate.store_decision

    async def store_decision(db, item, *args, **options):
        if item.issue_number == 1:
            raise OperationalError("UPDATE private text", {}, Exception("database is locked"))
        return await real(db, item, *args, **options)

    monkeypatch.setattr(dependency_gate, "store_decision", store_decision)
    team.github.listed = {1: [], 2: []}

    rows = await team.poll()

    assert states(rows) == {1: "pending", 2: "dispatched"} and rows[1].dependency_checked_at is None
    assert "OperationalError" in caplog.text and "private text" not in caplog.text


async def test_release_that_fails_does_not_end_the_round(team, monkeypatch, caplog):
    """The hold and the reservation stay, the next item is decided, and the next round releases."""
    real, failing = github_workspace_service.force_release_acquisition, [True]

    async def release(db, *args, **options):
        if failing:
            failing.pop()
            await db.execute(select(GithubWorkspace.id))  # the real one also fails in an open transaction
            raise OperationalError("UPDATE private text", {}, Exception("database is locked"))
        return await real(db, *args, **options)

    monkeypatch.setattr(github_workspace_service, "force_release_acquisition", release)
    await team.reserve(3)
    team.github.listed = {3: [team.blocker(40)], 4: []}

    rows = await team.poll()

    assert team.stages == STAGES and states(rows) == {3: "pending", 4: "pending"}
    assert (reason(rows[3]), rows[3].owner_slot_id) == ("blocked", team.ids.builder) and rows[4].dependency_checked_at
    assert "issue 3 of scope" in caplog.text and "OperationalError" in caplog.text
    assert "private text" not in caplog.text

    rows = await team.poll()

    assert states(rows) == {3: "pending", 4: "dispatched"} and rows[3].owner_slot_id is None


async def test_rest_limit_during_the_evaluation_ends_the_poll(team):
    """As today. The free item is decided, and it starts when GitHub answers again."""
    team.github.listed = {1: [team.blocker(40)], 2: []}
    team.github.answers[HEAD_OF_BASE] = httpx.Response(429, headers={"retry-after": "60"}, json={})

    with pytest.raises(GithubRateLimited):
        await team.poll()

    assert states(await team.seen()) == {1: "pending", 2: "pending"} and team.stages == []


async def test_limit_of_the_links_starts_items_without_links(team):
    """GraphQL has a limit of its own."""
    team.github.listed = {1: [team.blocker(40)], 2: []}
    team.github.links_failure = httpx.Response(403, json={}, headers={
        "x-ratelimit-limit": "5000", "x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(time.time()) + 600)})

    rows = await team.poll()

    assert states(rows) == {1: "pending", 2: "dispatched"} and reason(rows[1]) == "links_unread"


@pytest.mark.parametrize("when", ["unreadable", "after-the-list", "label-removed"])
async def test_started_item_whose_issue_was_not_read_is_left_alone(team, when):
    """An unknown is not a removed label: the item neither starts nor becomes a problem for a person."""
    item = await team.add(1, first_brief_at=JANUARY,
                          dispatch_status="dispatched" if when == "after-the-list" else "pending")
    team.github.listed = {2: [team.blocker(40)]}
    team.github.answers[f"{ISSUES}/1"] = (
        team.github.issue(1, labels=()) if when == "label-removed" else httpx.Response(502))
    if when == "after-the-list":
        team.github.during["/graphql"] = lambda: team.change(GithubWorkItem, item, dispatch_status="pending")

    row = (await team.poll())[1]

    if when == "label-removed":
        assert (row.dispatch_status, row.escalation_reason) == ("escalated", "dispatch_label_removed")
    else:
        assert (row.dispatch_status, row.escalation_reason, row.dependency_checked_at) == ("pending", None, None)


@pytest.mark.parametrize("values", [
    {"repo_name": "Other"}, {"dispatch_label": "other"}, {"base_ref": "origin/other"},
], ids=["repository", "label", "base"])
@pytest.mark.parametrize("during", ["/graphql", "/git/ref/"], ids=["before-admission", "evaluation"])
async def test_changed_scope_starts_nothing_in_this_round(team, during, values):
    await team.add(1)
    team.github.listed = {1: [], 2: [team.blocker(40)]}
    team.github.during[during] = lambda: team.change(TeamGithubScope, team.ids.scope, **values)

    rows = await team.poll()

    assert set(states(rows).values()) == {"pending"} and "verification" in team.stages  # and nothing is escalated
    if during == "/graphql":
        assert {row.dependency_checked_at for row in rows.values()} == {None}
        assert (2 in rows) == ("base_ref" in values)


@pytest.mark.parametrize("why", ["dispatch_paused", "leader_unavailable"])
async def test_held_item_that_cannot_start_anyway_changes_once(team, why):
    """#3041: it looked changed in every poll. The reason goes away with its cause."""
    await team.change(AgentTeamPreset, team.ids.preset, **(
        {"dispatch_paused": True} if why == "dispatch_paused" else {"leader_slot_id": None}))
    await team.add(1)
    team.github.listed = {1: [team.blocker(40)]}
    first = (await team.poll())[1]
    assert (reason(first), first.pending_reason) == ("blocked", why)

    second = (await team.poll())[1]

    assert (second.updated_at, second.pending_reason) == (first.updated_at, why)
    assert second.dependency_checked_at > first.dependency_checked_at
    if why == "leader_unavailable":  # the end of a pause clears its reason itself
        await team.change(AgentTeamPreset, team.ids.preset, leader_slot_id=team.ids.leader)
        last = (await team.poll())[1]
        assert (reason(last), last.pending_reason, last.dispatch_status) == ("blocked", None, "pending")


async def test_gated_round_finds_a_renamed_repository(team):
    team.github.listed = {1: []}
    team.github.answers |= {
        "/repos/Acme/App": httpx.Response(301, headers={"location": "https://api.github.com/repositories/1"}),
        "/repositories/1": {"id": 1, "full_name": "Acme/New"}}

    await team.poll()

    async with team.store() as db:
        finding, = await db.scalars(select(OperationsFinding).where(OperationsFinding.kind == "repository_renamed"))
    assert "Acme/New" in finding.detail


@pytest.mark.parametrize("field, value", [
    ("title", None), ("html_url", None), ("html_url", "https://github.com/Acme/App/issues/2"),
])
async def test_issue_without_its_text_or_address_is_not_admitted(team, field, value):
    team.github.listed = {1: []}
    team.github.changes[1][field] = value

    with pytest.raises(GithubClientResponseError):
        await team.poll()

    assert await team.seen() == {}
