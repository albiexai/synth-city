"""DP-D10a2 (#3085): the start check in a whole round of the scheduler, and what it writes.

Each test changes GitHub or the database after the poll has let the items go.
Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.models.database import (
    AgentTeamPreset, FactoryAuditEvent, GithubWorkItem, GithubWorkspace, MailMessage, TeamGithubScope,
)
from app.services import github_coordination_service
from app.services.github_rate_limit_service import GithubRateLimited
from app.services.github_workspace_service import GithubWorkspaceCredentialRevokeError, github_workspace_service
from tests.agent_teams.test_delivery_records import JANUARY
from tests.agent_teams.test_dependency_poll import (  # noqa: F401 - with the fixture
    AREA, ISSUES, MARK, READY, reason, states, team,
)
from tests.agent_teams.test_dependency_start_check import DESIGN, other_team
from tests.agent_teams.test_github_dispatch_service import (  # noqa: F401 - the fixtures
    host_has_enough_memory, no_discovered_panes,
)
from tests.agent_teams.test_repository_identity import store  # noqa: F401 - the fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

ISSUE = f"{ISSUES}/1"
LATER = "2026-12-02T00:00:00Z"


def labels(*names):
    return {"labels": [{"name": name} for name in names]}


def after_the_poll(team, *, blockers=(), answer=None, **fields):  # noqa: F811
    """What the second reading of issue 1 finds."""
    async def change():
        team.github.listed[1] = list(blockers)
        team.github.changes[1] = {**team.github.changes[1], "updated_at": LATER, **fields}
        if answer is not None:
            team.github.answers[ISSUE] = answer

    team.github.during[ISSUE] = change


def checks(team):  # noqa: F811
    """The issues that a start check has read."""
    return [path for path in team.github.sent if path.startswith(f"{ISSUES}/")]


async def lease(team):  # noqa: F811
    async with team.store() as db:
        return (await db.execute(select(GithubWorkspace.leased_item_id, GithubWorkspace.lease_token).where(
            GithubWorkspace.id == team.ids.workspace))).one()


@pytest.mark.parametrize("full, why", [("builder", "queued_slot_busy"), ("repository", "queued_repo_cap")])
async def test_busy_builder_costs_no_request(team, full, why):  # noqa: F811
    await team.reserve(9)
    await team.change(GithubWorkItem, (await team.seen())[9].id, dispatch_status="escalated",
                      owner_slot_id=team.ids.builder if full == "builder" else None)
    if full == "repository":
        await team.change(TeamGithubScope, team.ids.scope, max_concurrent_dispatched=1)
    team.github.listed = {1: [], 2: [], 9: []}

    rows = await team.poll()

    assert checks(team) == [] and {rows[number].pending_reason for number in (1, 2)} == {why}


async def test_ten_waiting_items_and_one_free_builder_cost_one_read(team):  # noqa: F811
    team.github.listed = {number: [] for number in range(1, 11)}

    rows = await team.poll()

    assert checks(team) == [ISSUE]
    assert states(rows) == {1: "dispatched", **dict.fromkeys(range(2, 11), "pending")}


async def test_prepared_item_does_not_block_itself(team):  # noqa: F811
    """It occupies its own builder and a place of the repository. Its brief has the text of the second reading."""
    await team.reserve(1)
    await team.change(TeamGithubScope, team.ids.scope, max_concurrent_dispatched=1)
    team.github.listed = {1: []}
    after_the_poll(team, body="New text")

    rows = await team.poll()

    assert (checks(team), states(rows)) == ([ISSUE], {1: "dispatched"})
    async with team.store() as db:
        assert "New text" in (await db.scalars(select(MailMessage.body_markdown))).one()


@pytest.mark.parametrize("found, status, why", [
    ("held", "pending", None), ("closed", "cancelled", None), ("label", "cancelled", None),
    ("rerouted", "pending", None), ("other-team", "cancelled", None), ("unreadable", "pending", "issue_unreadable"),
])
async def test_every_refusal_frees_builder_and_workspace(team, found, status, why):  # noqa: F811
    """The next item takes both in the same poll."""
    await other_team(team, "v2")
    await team.reserve(1)
    team.github.listed = {1: [], 2: []}
    after_the_poll(team, **{
        "held": {"blockers": [team.blocker(40)]}, "closed": {"state": "closed"}, "label": labels(AREA),
        "rerouted": labels(READY, AREA, DESIGN), "other-team": {"milestone": {"number": 2, "title": "v2"}},
        "unreadable": {"answer": httpx.Response(502)}}[found])

    rows = await team.poll()

    first, second = rows[1], rows[2]
    assert (first.dispatch_status, first.pending_reason, first.owner_slot_id, first.dispatch_nonce) == (
        status, why, None, None)
    assert (second.dispatch_status, second.owner_slot_id) == ("dispatched", team.ids.builder)
    assert (await lease(team)).leased_item_id == second.id
    assert (reason(first), first.dependency_hold and first.dependency_hold["source"]) == (
        ("blocked", "start") if found == "held" else (None, None))
    async with team.store() as db:
        ended = (await db.execute(select(FactoryAuditEvent.event_kind, FactoryAuditEvent.sanitized_reason).where(
            FactoryAuditEvent.item_id == first.id,
            FactoryAuditEvent.event_kind.in_(["work_item_withdrawn", "stopped_work_item_ended"])))).all()
    assert ended == {
        "closed": [("work_item_withdrawn", "issue_closed")], "label": [("work_item_withdrawn", "label_removed")],
        "other-team": [("stopped_work_item_ended", "The issue left this team's backlog milestone.")]}.get(found, [])


async def test_issue_of_two_teams_is_given_to_neither(team):  # noqa: F811
    """#3090: the second team gets the milestone after the poll. The issue has left no milestone."""
    await team.change(AgentTeamPreset, team.ids.preset, backlog_milestone="v2")
    await team.reserve(1)
    team.github.listed = {1: []}
    team.github.changes[1]["milestone"] = {"number": 2, "title": "v2"}

    team.github.during[ISSUE] = lambda: other_team(team, "v2")
    row = (await team.poll())[1]

    assert (row.dispatch_status, row.owner_slot_id, await lease(team)) == ("pending", None, (None, None))


@pytest.mark.parametrize("found", ["held", "label", "other-team", "unreadable"])
async def test_started_item_keeps_its_reservation(team, found):  # noqa: F811
    """Its work can still exist. A removed label is a question for a person, as before (#3090)."""
    await other_team(team, "v2")
    await team.reserve(1)
    item = (await team.seen())[1]
    await team.change(GithubWorkItem, item.id, first_brief_at=JANUARY,
                      attention_disposition=MARK if found == "held" else None)
    if found == "held":  # delivered here, and open again on GitHub
        await team.add(5, dispatch_status="merged")
        team.github.answers[f"{ISSUES}/5"] = {**team.github.issue(5), "state_reason": None}
    team.github.listed = {1: []}
    after_the_poll(team, **{"held": {}, "label": labels(AREA), "unreadable": {"answer": httpx.Response(502)},
                            "other-team": {"milestone": {"number": 2, "title": "v2"}}}[found])

    row = (await team.poll())[1]

    assert (row.dispatch_nonce, row.owner_slot_id, await lease(team)) == ("nonce", team.ids.builder, (item.id, "lease"))
    assert (row.dispatch_status, row.escalation_reason, row.pending_reason, reason(row)) == {
        "held": ("pending", None, None, "blocked"), "label": ("escalated", "dispatch_label_removed", None, None),
        "other-team": ("pending", None, None, None), "unreadable": ("pending", None, "issue_unreadable", None)}[found]


async def test_the_ready_label_of_another_case_starts_the_issue(team):  # noqa: F811
    """#3670: the poll keeps the reservation, and the start check keeps it too."""
    await team.reserve(1)
    team.github.listed = {1: []}
    team.github.changes[1] = labels(READY.upper(), AREA)
    after_the_poll(team, **labels(READY.title(), AREA))

    row = (await team.poll())[1]

    assert (row.dispatch_status, row.pending_reason) == ("dispatched", None) and checks(team) == [ISSUE]


async def test_begun_work_with_the_ready_label_of_another_case_goes_on(team):  # noqa: F811
    await team.reserve(1)
    await team.change(GithubWorkItem, (await team.seen())[1].id, first_brief_at=JANUARY)
    team.github.listed = {1: []}
    team.github.changes[1] = labels(READY.upper(), AREA)

    row = (await team.poll())[1]

    assert (row.dispatch_status, row.escalation_reason) == ("dispatched", None)


async def test_rest_limit_of_the_start_check_ends_the_round(team):  # noqa: F811
    await team.reserve(1)
    team.github.listed = {1: [], 2: []}
    after_the_poll(team, answer=httpx.Response(429, headers={"retry-after": "60"}, json={}))

    with pytest.raises(GithubRateLimited):
        await team.poll()

    row = (await team.seen())[1]
    assert (row.dispatch_nonce, row.pending_reason, (await lease(team)).lease_token) == ("nonce", None, "lease")
    assert checks(team) == [ISSUE] and team.stages == []


@pytest.mark.parametrize("change", ["hold", "later-decision", "repository", "operator-hold"])
async def test_change_during_the_check_wins(team, monkeypatch, change):  # noqa: F811
    """The decision of another controller stands. After a change of the repository or in an operator hold, nothing is
    written and nothing starts."""
    await team.reserve(1)
    item = (await team.seen())[1]
    team.github.listed = {1: [], 2: []}

    async def during():
        if change == "hold":
            await team.change(GithubWorkItem, item.id, dependency_hold={"held": True})
        elif change == "later-decision":
            team.github.listed[1] = [team.blocker(40)]
            await team.change(GithubWorkItem, item.id, dependency_checked_at=datetime.utcnow() + timedelta(days=1))
        elif change == "repository":
            await team.change(TeamGithubScope, team.ids.scope, repo_name="Other")
        else:
            team.github.answers[ISSUE] = httpx.Response(502)
            monkeypatch.setattr(github_coordination_service, "hold_code", lambda: "operator_hold")

    team.github.during[ISSUE] = during

    rows = await team.poll()

    assert (rows[1].dispatch_status, rows[1].dispatch_nonce) == ("pending", "nonce")
    assert await lease(team) == (item.id, "lease")
    assert rows[2].dispatch_status == "pending" and checks(team) == [ISSUE]


@pytest.mark.parametrize("error, why", [
    (GithubWorkspaceCredentialRevokeError("Unable to revoke the workspace push credential"), "workspace_not_released"),
    (OperationalError("UPDATE private text", {}, Exception("database is locked")), None),
], ids=["credential", "database"])
async def test_failed_release_stores_no_part_of_the_refusal(team, monkeypatch, caplog, error, why):  # noqa: F811
    """The item keeps what it had reserved until a later poll. The round goes on with the next item."""
    monkeypatch.setattr(github_workspace_service, "revoke_push_token", AsyncMock(side_effect=error))
    await team.reserve(1)
    team.github.listed = {1: [], 2: []}
    after_the_poll(team, blockers=[team.blocker(40)])

    rows = await team.poll()

    row = rows[1]
    assert rows[2].pending_reason == "queued_slot_busy" and "remind_held_leases" in team.stages
    assert "private text" not in caplog.text
    assert (row.dispatch_status, row.pending_reason) == ("pending", why)
    assert row.dispatch_nonce == "nonce" and row.dependency_hold is None and (await lease(team)).lease_token == "lease"
