"""DP-D17 (#2703): with the dependency gate, a ready list that cannot be read stops only new work.

Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import select

from app.models.database import AgentTeamPreset, AgentTeamSlot, GithubWorkspace, OperationsFinding, TeamGithubScope
from app.services.github_rate_limit_service import GithubRateLimited
from app.services.operations_health_service import operations_health_service
from tests.agent_teams.test_dependency_poll import AREA, ISSUES, READY, STAGES, states, team  # noqa: F401 - the fixture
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
    assert rows[1].dependency_checked_at is None and team.github.sent == [ISSUES]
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


async def test_dispatch_without_the_gate_is_unchanged(team):  # noqa: F811
    """The gate is off until DP-D17b: a failed list ends the round, and an issue with an open blocker starts."""
    team.github.listed = {1: [team.blocker(40)]}
    team.github.answers[f"{ISSUES}/1"] = team.github.issue(1, labels=(READY, AREA))
    for _ in range(3):
        fail_once(team)
        with pytest.raises(httpx.ConnectError):
            await team.poll(gate=None)
    assert team.stages == [] and await team.seen() == {} and await findings(team) == []

    rows = await team.poll(gate=None)

    assert states(rows) == {1: "dispatched"} and team.github.sent == [ISSUES, f"{ISSUES}/1"]
    assert team.stages == STAGES and rows[1].dependency_checked_at is None
