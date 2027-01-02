"""DP-D12 (#2702): a "waiting" mark follows the same rules as a link, and stays until the brief is stored.

Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
from unittest.mock import AsyncMock

import httpx
import pytest

from app.models.database import GithubWorkItem, GithubWorkspace
from app.models.schemas import SplitWorkItemRequest, WaitWorkItemRequest
from app.services import dependency_gate
from app.services.dependency_display_service import load_cycles
from app.services.dependency_rules import from_json, to_json
from app.services.factory_audit_service import derive_actor
from app.services.github_dispatch_service import (
    BriefNotStored, GithubAuthModeUnresolved, github_dispatch_service,
)
from app.services.github_work_item_disposition_service import clear_disposition, record_disposition
from app.services.github_workspace_service import GithubWorkspaceConfigError, github_workspace_service
from tests.agent_teams.test_delivery_records import JANUARY, _merge
from tests.agent_teams.test_dependency_cycles import app, judged
from tests.agent_teams.test_dependency_poll import (  # noqa: F401 - with the fixture
    HEAD_OF_BASE, ISSUES, MARK, reason, states, team,
)
from tests.agent_teams.test_github_dispatch_service import (  # noqa: F401 - the fixtures
    host_has_enough_memory, no_discovered_panes,
)
from tests.agent_teams.test_repository_identity import store  # noqa: F401 - the fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

ISSUE, MARKED = f"{ISSUES}/1", f"{ISSUES}/5"
SHA = "c" * 40
STARTED = pytest.mark.parametrize("started", [None, JANUARY], ids=["unstarted", "started"])


def marked_issue(team, state="open", why=None):  # noqa: F811
    """What GitHub says about the issue of ``MARK``."""
    team.github.answers[MARKED] = {**team.github.issue(5), "state": state, "state_reason": why}


def held(row):
    return row.dispatch_status, reason(row), row.dependency_hold and row.dependency_hold["source"]


@pytest.fixture
def one(team):  # noqa: F811
    """Issue 1 has no link, only the mark, and the issue of the mark is open."""
    async def add(number=1, **values):
        team.github.listed[number] = []
        return await team.add(number, **{"attention_disposition": MARK, **values})

    marked_issue(team)
    return add


@pytest.mark.parametrize("done", ["to-another-branch", "by-hand"])
async def test_old_mark_follows_the_done_rules(team, one, done):  # noqa: F811
    """The old rule in SQL took any merged item of the number, and never an issue without one."""
    await one()
    marked_issue(team, "closed", "completed")
    if done == "to-another-branch":
        await _merge(team.store, await team.add(5, dispatch_status="merged", pr_number=9), 9, at=JANUARY, commit=SHA)
        path = f"/repos/Acme/App/compare/{SHA}...{'e' * 40}"
        team.github.answers |= {path: {
            "url": f"https://api.github.com{path}", "base_commit": {"sha": SHA},
            "merge_base_commit": {"sha": "d" * 40}, "status": "diverged"},
            "/repos/Acme/App/pulls/9": httpx.Response(404)}

    row = (await team.poll())[1]

    if done == "by-hand":
        assert (row.dispatch_status, row.dependency_hold, row.attention_disposition) == ("dispatched", None, None)
    else:
        assert held(row) == ("pending", "merge_not_in_base", "poll") and row.attention_disposition == MARK


async def test_migrated_started_mark_is_not_selected(team, one):  # noqa: F811
    """The start check would hold it too. It is not even asked."""
    await one(first_brief_at=JANUARY)

    for _ in range(2):
        row = (await team.poll())[1]

        assert held(row) == ("pending", "blocked", "poll") and row.attention_disposition == MARK
        assert team.github.sent.count(MARKED) == 1 and ISSUE not in team.github.sent


@STARTED
@pytest.mark.parametrize("earlier", ["never-judged", "judged"])
async def test_unread_mark_holds(team, one, started, earlier):  # noqa: F811
    """Also with a confirmed total of 0 links, and when the stored evaluation has no result for the mark."""
    await one(first_brief_at=started)
    if earlier == "judged":
        assert held((await team.poll())[1]) == ("pending", "blocked", "poll")
    team.github.answers[MARKED] = httpx.Response(502)

    for _ in range(2):
        row = (await team.poll())[1]

        assert held(row) == ("pending", "links_unread", "poll")
        assert not from_json(row.dependency_hold).results and row.attention_disposition == MARK
        assert ISSUE not in team.github.sent


@STARTED
async def test_marked_issue_is_read_again_before_the_start(team, one, started):  # noqa: F811
    await one(first_brief_at=started)
    marked_issue(team, "closed", "completed")

    async def reopened():
        marked_issue(team, "open", "reopened")

    team.github.during[ISSUE] = reopened

    row = (await team.poll())[1]

    assert held(row) == ("pending", "blocked", "start") and row.attention_disposition == MARK
    assert team.github.sent.count(MARKED) == 2


async def test_marked_item_does_not_start_when_the_reading_fails(team, one):  # noqa: F811
    """Two items wait for the same issue. The round reads it once for the poll and once for the starts."""
    await one(1)
    await one(2)
    marked_issue(team, "closed", "completed")

    async def unreadable():
        team.github.answers[MARKED] = httpx.Response(502)

    team.github.during[ISSUE] = unreadable

    rows = await team.poll()

    assert [held(rows[number]) for number in (1, 2)] == [("pending", "links_unread", "start")] * 2
    assert team.github.sent.count(MARKED) == 2


@pytest.mark.parametrize("failure", ["workspace", "authentication", "preparation", "brief"])
@STARTED
async def test_mark_survives_a_missing_workspace_and_a_failed_preparation(
    team, one, monkeypatch, failure, started,  # noqa: F811
):
    item = await one(first_brief_at=started)
    marked_issue(team, "closed", "completed")
    with monkeypatch.context() as patch:
        if failure == "workspace":
            await team.change(GithubWorkspace, team.ids.workspace, enabled=False)
        elif failure == "authentication":
            patch.setattr(github_dispatch_service, "_resolve_scope_auth_mode",
                          AsyncMock(side_effect=GithubAuthModeUnresolved("fixture")))
        elif failure == "preparation":
            patch.setattr(github_workspace_service, "configure_dispatch_worktree",
                          AsyncMock(side_effect=GithubWorkspaceConfigError("fixture")))
        else:
            patch.setattr(github_dispatch_service, "store_assignment", AsyncMock(side_effect=BriefNotStored("fixture")))
        row = (await team.poll())[1]

    assert row.pending_reason == {"workspace": "queued_no_workspace", "brief": "brief_not_stored"}.get(
        failure, "queued_auth_mode_unresolved")
    assert (row.dispatch_status, row.attention_disposition) == ("pending", MARK)

    await team.change(GithubWorkspace, team.ids.workspace, enabled=True)
    marked_issue(team, "open", "reopened")
    row = (await team.poll())[1]

    assert held(row) == ("pending", "blocked", "poll") and ISSUE not in team.github.sent
    marked_issue(team, "closed", "completed")
    row = (await team.poll())[1]

    assert (row.id, row.dispatch_status, row.attention_disposition) == (item, "dispatched", None)


async def test_item_at_work_goes_on(team, one):  # noqa: F811
    """A mark is about the next start only. Nobody reads its issue for an item that is being worked on."""
    await one(dispatch_status="dispatched", first_brief_at=JANUARY, owner_slot_id=team.ids.builder)
    before = (await team.seen())[1]
    team.github.answers[MARKED] = httpx.Response(502)

    row = (await team.poll())[1]

    assert MARKED not in team.github.sent
    assert (row.dispatch_status, row.owner_slot_id, row.dependency_hold, row.dependency_checked_at) == (
        "dispatched", before.owner_slot_id, None, None)


@STARTED
async def test_poll_stores_only_the_evaluation_of_a_stopped_item(team, one, started):  # noqa: F811
    stopped = {"dispatch_status": "escalated", "status_note": "Stopped", "first_brief_at": started}
    await one(**stopped)
    await one(2, **stopped, attention_disposition=None)
    await one(3, **stopped, attention_disposition={"kind": "split", "audit_event_id": 8, "part_issue_numbers": [6, 7]})
    team.github.listed = {}  # their label is gone, so nothing else of the round changes them
    team.github.answers |= {f"{ISSUES}/{number}": team.github.issue(number, labels=()) for number in (1, 2, 3)}
    before = await team.seen()

    for state, why, done in (("open", None, False), ("closed", "completed", True)):
        marked_issue(team, state, why)
        rows = await team.poll()

        [result] = from_json(rows[1].dependency_hold).results
        assert (result.from_mark, result.done, result.blocker.number) == (True, done, 5)
        assert rows[1].dependency_checked_at and team.github.sent.count(MARKED) == 1
        assert (rows[2], rows[3]) == (before[2], before[3])
        assert {**rows[1]._mapping, "dependency_hold": None, "dependency_checked_at": None} == dict(before[1]._mapping)

    async with team.store() as db:  # a person retries it, and that takes the mark away
        item = await db.get(GithubWorkItem, rows[1].id)
        await github_dispatch_service.reset_for_retry(db, item)
        assert (item.dispatch_status, item.dependency_hold, item.dependency_checked_at) == ("pending", None, None)


@pytest.mark.parametrize("other", [
    SplitWorkItemRequest(kind="split", part_issue_numbers=[6, 7], reason="Smaller issues own the work"),
    WaitWorkItemRequest(kind="waiting", dependency_issue_number=6, reason="Wait for the other migration"),
], ids=["split", "other-issue"])
async def test_replaced_mark_of_a_stopped_item_leaves_no_cycle(team, one, other):  # noqa: F811
    """#1 waits for #5 only by its mark, and #5 is blocked by #1. No poll evaluates a split again."""
    links = {"dependency_hold": to_json(judged(1, 9)), "dependency_checked_at": JANUARY}
    item = await one(dispatch_status="escalated", attention_disposition=None, **links)
    shown = {(team.ids.scope, 5): judged(5, 1)}

    async def mark(request):
        """Mark #1. What is stored about it then, and the cycles that the pages show."""
        async with team.store() as db:
            await record_disposition(db, scope_id=team.ids.scope, work_item_id=item, request=request,
                                     actor=derive_actor(actor_kind="operator"))
        row = (await team.seen())[1]
        async with team.store() as db:
            cycles = {cycle.issues for cycle in (await load_cycles(db, shown)).values()}
        return {name: getattr(row, name) for name in links}, cycles

    first = WaitWorkItemRequest(kind="waiting", dependency_issue_number=5, reason="Wait for data migration")
    assert await mark(first) == (links, set())  # what a poll knew about the links is not about a mark
    row = (await team.poll())[1]
    evaluated = {name: getattr(row, name) for name in links}
    assert evaluated != links and await mark(first) == (evaluated, {tuple(app(1, 5))})  # an identical repeat

    assert await mark(other) == (dict.fromkeys(links), set())


async def test_marks_have_a_request_limit_of_their_own(team, one, monkeypatch):  # noqa: F811
    """Waiting items come first. What is not read stays unknown."""
    monkeypatch.setattr(dependency_gate, "ROUND_MARKS", 1)
    await one(2, dispatch_status="escalated", attention_disposition={**MARK, "dependency_issue_number": 6})
    await one(3)

    rows = await team.poll()

    assert held(rows[3]) == ("pending", "blocked", "poll") and f"{ISSUES}/6" not in team.github.sent
    assert reason(rows[2]) == "links_unread" and HEAD_OF_BASE in team.github.sent


async def test_split_mark_releases_nothing(team, one):  # noqa: F811
    """All parts of issue 5 are merged. Issue 5 is still not done, so what waits for it goes on waiting."""
    await one()
    await team.add(5, dispatch_status="escalated", attention_disposition={
        "kind": "split", "audit_event_id": 8, "part_issue_numbers": [6, 7]})
    for part in (6, 7):
        await team.add(part, dispatch_status="merged", pr_number=part)

    rows = await team.poll()

    assert states(rows) == {1: "pending", 5: "escalated", 6: "merged", 7: "merged"}
    assert rows[1].attention_disposition == MARK


@STARTED
async def test_cleared_mark_lets_the_item_start(team, one, started):  # noqa: F811
    item = await one(first_brief_at=started)
    team.github.answers[ISSUE] = team.github._ready(1)
    assert (await team.poll())[1].dispatch_status == "pending"

    async with team.store() as db:
        cleared = await clear_disposition(db, scope_id=team.ids.scope, work_item_id=item, reason="Not needed",
                                          actor=derive_actor(actor_kind="operator"))

    assert cleared.cleared
    row = (await team.poll())[1]
    assert (row.dispatch_status, row.dependency_hold, row.attention_disposition) == ("dispatched", None, None)


@pytest.mark.parametrize("change", [
    {"attention_disposition": None}, {"dependency_hold": {"mark_event_id": 7}}], ids=["cleared", "held"])
async def test_mark_that_changes_during_the_start_check_waits_for_the_next_round(
    team, one, monkeypatch, change,  # noqa: F811
):
    item, acquire = await one(first_brief_at=JANUARY), AsyncMock(wraps=github_workspace_service.acquire)
    monkeypatch.setattr(github_workspace_service, "acquire", acquire)
    marked_issue(team, "closed", "completed")
    team.github.during[ISSUE] = lambda: team.change(GithubWorkItem, item, **change)

    assert states(await team.poll()) == {1: "pending"} and not acquire.await_count
    assert states(await team.poll()) == {1: "dispatched"}
