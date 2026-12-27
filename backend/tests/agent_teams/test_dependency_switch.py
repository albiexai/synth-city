"""DP-D17 (#2703, #3174): links hold work, and a ready list that cannot be read stops only new work.

Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
import inspect
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import select

from app.config import settings
from app.main import github_dispatch_scheduler
from app.models.factory_schemas import WorkFilters
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, GithubWorkItem, GithubWorkspace, OperationsFinding, TeamGithubScope,
)
from app.services.agent_team_campaign_service import AgentTeamCampaignService
from app.services.dependency_gate import DependencyGate
from app.services.factory_projection_service import work_list
from app.services.github_dispatch_scheduler import GithubDispatchScheduler
from app.services.github_dispatch_service import GithubDispatchService
from app.services.github_rate_limit_service import GithubRateLimited
from app.services.operations_health_service import operations_health_service
from tests.agent_teams.test_dependency_poll import (  # noqa: F401 - the fixture
    AREA, ISSUES, READY, STAGES, reason, states, team,
)
from tests.agent_teams.test_github_dispatch_service import (  # noqa: F401 - the fixtures
    host_has_enough_memory, no_discovered_panes,
)
from tests.agent_teams.test_repository_identity import store  # noqa: F401 - the fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]


@pytest.fixture(autouse=True)
def health(monkeypatch, store):  # noqa: F811
    monkeypatch.setattr(operations_health_service, "_session", store)
    monkeypatch.setattr(operations_health_service, "_ready_list", {})


def fail_once(team, error=None):  # noqa: F811
    """GitHub does not answer the next request for the ready list."""
    async def fail():
        raise error or httpx.ConnectError("private text")

    team.github.during[ISSUES] = fail


async def findings(team):  # noqa: F811
    async with team.store() as db:
        return (await db.execute(select(OperationsFinding.status, OperationsFinding.detail).where(
            OperationsFinding.kind == "ready_list_unreadable").order_by(OperationsFinding.id))).all()


@pytest.mark.parametrize("failure", ["no answer", "unusable issue"])
async def test_failed_ready_list_keeps_monitoring_and_verification(team, caplog, failure):  # noqa: F811
    """Nothing is admitted, withdrawn, decided or started. The next complete list does all of it."""
    await team.add(1)
    await team.add(3)
    team.github.answers[f"{ISSUES}/3"] = team.github.issue(3, labels=())
    team.github.listed = {1: [], 2: []}
    if failure == "no answer":
        fail_once(team)
    else:
        team.github.changes[2]["title"] = ""

    rows = await team.poll()

    assert team.stages == STAGES and states(rows) == {1: "pending", 3: "pending"}
    # The name was never asked, so it is due. A failed list asks for it too, because a rename makes every list fail.
    assert rows[1].dependency_checked_at is None and team.github.sent == [ISSUES, "/repos/acme/app"]
    assert "could not be read" in caplog.text and "private text" not in caplog.text

    team.github.changes[2].pop("title", None)
    assert states(await team.poll()) == {1: "dispatched", 2: "pending", 3: "cancelled"}


async def test_failed_scope_does_not_stop_the_other_team(team):  # noqa: F811
    async with team.store.begin() as db:
        preset = AgentTeamPreset(name="Other", autonomy_enabled=True)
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
        db.add(GithubWorkspace(scope_id=scope.id, path="/nonexistent/2"))
        other = scope.id
    team.github.listed = {1: []}
    fail_once(team)

    rows = await team.poll()

    assert (rows[1].scope_id, rows[1].dispatch_status) == (other, "dispatched")
    assert team.stages == [*STAGES, *STAGES]


async def test_third_failed_list_in_a_row_opens_the_finding(team):  # noqa: F811
    for failed in (True, True, False, True, True):
        if failed:
            fail_once(team)
        await team.poll()
    assert await findings(team) == []

    fail_once(team)
    await team.poll()

    (status, detail), = await findings(team)
    assert status == "open" and "3 polls in a row (ConnectError)" in detail and "private text" not in detail

    await team.poll()
    assert [row.status for row in await findings(team)] == ["resolved"]


async def test_rate_limit_of_the_ready_list_ends_the_round(team):  # noqa: F811
    """As today. It is no failure of the list."""
    for _ in range(3):
        fail_once(team, GithubRateLimited(datetime.now(timezone.utc), httpx.Request("GET", "https://api.github.com")))
        with pytest.raises(GithubRateLimited):
            await team.poll()

    assert team.stages == [] and await findings(team) == []


async def test_first_poll_after_the_upgrade_holds_before_it_dispatches(team):  # noqa: F811
    """Issue 1 waited before the upgrade, so nobody has evaluated it."""
    await team.add(1)
    team.github.listed = {1: [team.blocker(40)], 2: []}

    rows = await team.poll()

    assert states(rows) == {1: "pending", 2: "dispatched"}
    assert (reason(rows[1]), rows[1].first_brief_at) == ("blocked", None)


async def test_ready_issue_101_starts(team):  # noqa: F811
    """GitHub gives 100 issues on a page."""
    team.github.listed = {**{number: [team.blocker(500)] for number in range(1, 101)}, 101: []}

    rows = await team.poll()

    assert [number for number, row in rows.items() if row.dispatch_status == "dispatched"] == [101]


async def test_no_request_per_waiting_item(team):  # noqa: F811
    """One half waits for a blocker, the other half for the builder."""
    async def requests(waiting):
        team.github.listed = {1: [], **{number: [team.blocker(500)] if number % 2 else []
                                        for number in range(2, waiting + 2)}}
        rows = await team.poll()
        assert len(rows) == waiting + 1 and rows[1].dispatch_status == "dispatched"
        return team.github.sent.copy()

    await requests(2)  # it also starts issue 1, and reads the number of the repository
    few = await requests(2)

    assert await requests(40) == few


async def test_held_item_does_not_take_the_builder_or_a_place(team):  # noqa: F811
    await team.reserve(1)
    await team.change(GithubWorkItem, (await team.seen())[1].id, dispatch_priority=1)
    team.github.changes[1]["labels"].append({"name": "priority:1"})
    team.github.listed = {1: [team.blocker(40)], 2: [], 3: []}

    rows = await team.poll()

    assert states(rows) == {1: "pending", 2: "dispatched", 3: "pending"}
    assert (rows[1].owner_slot_id, rows[2].owner_slot_id) == (None, team.ids.builder)
    assert f"{ISSUES}/1" not in team.github.sent  # the round does not even look at it
    # A held item that has started keeps its builder. It has no position, and stands after the others in the list.
    await team.change(GithubWorkItem, rows[1].id, owner_slot_id=team.ids.builder)
    async with team.store() as db:
        queue = await work_list(db, WorkFilters(owner_slot_id=team.ids.builder, category="queued"), 20, None)
        campaign = await AgentTeamCampaignService().summary(db, team.ids.preset)
    assert [(row.item.issue_number, row.owner_queue_position) for row in queue.items] == [(3, 1), (1, None)]
    assert [(row.issue_number, row.dispatch_position) for row in campaign.dispatch_order] == [(3, 1)]


async def test_label_removed_while_paused_is_withdrawn(team):  # noqa: F811
    await team.change(AgentTeamPreset, team.ids.preset, dispatch_paused=True)
    await team.add(1)
    team.github.answers[f"{ISSUES}/1"] = team.github.issue(1, labels=(AREA,))

    row = (await team.poll())[1]

    assert row.dispatch_status == "cancelled" and row.milestone_replaced_at


async def test_recovery_only_mode_is_unchanged(team, monkeypatch):  # noqa: F811
    """It reads no list, evaluates nothing and starts nothing."""
    await team.add(1)
    team.github.listed = {1: []}
    monkeypatch.setattr(settings, "github_recovery_only_attempt", f"{team.ids.scope}:99:9:{'a' * 16}:branch")
    before = await team.seen()

    assert await team.poll() == before and team.github.sent == team.stages == []


def test_production_never_runs_without_a_gate():
    """``main`` starts this scheduler. Nobody can make one, or a round of the dispatcher, without a gate."""
    assert type(github_dispatch_scheduler.dependencies) is DependencyGate
    assert "dependencies" not in inspect.signature(GithubDispatchScheduler).parameters
    given = inspect.signature(GithubDispatchService.dispatch_pending).parameters["gate_round"]
    assert given.default is inspect.Parameter.empty and "None" not in str(given.annotation)
