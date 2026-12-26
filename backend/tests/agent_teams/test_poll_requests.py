"""#3084: what the watcher asks GitHub after it has read its rows.

No transaction is open during a request, and nothing that changed during it is overwritten. The gated client refuses a
request inside a transaction. Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests
on PostgreSQL.
"""
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.models.database import AgentTeamPreset, FactoryAuditEvent, GithubWorkItem, TeamGithubScope
from app.services import factory_audit_service as audit, github_end_stopped_item_service as ending
from app.services import github_watcher_service as watcher_module
from app.services.github_dispatch_service import github_dispatch_service
from app.services.github_watcher_service import github_watcher_service
from tests.agent_teams.test_dependency_poll import ISSUES, team  # noqa: F401 - the fixture
from tests.agent_teams.test_github_dispatch_service import (  # noqa: F401 - the fixtures
    host_has_enough_memory, no_discovered_panes,
)
from tests.agent_teams.test_repository_identity import store  # noqa: F401 - the fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

ISSUE, PULLS = f"{ISSUES}/1", "/repos/Acme/App/pulls"
REPOSITORY = {"full_name": "Acme/App"}
PULL = {"number": 73, "state": "closed", "merged_at": None, "closed_at": "2026-12-01T00:00:00Z", "user": {"login": "b"},
        "base": {"ref": "main", "repo": REPOSITORY}, "head": {"ref": "head", "sha": "d" * 40, "repo": REPOSITORY}}
MERGED = {**PULL, "merged": True, "merged_at": "2026-12-01T00:00:00Z", "merge_commit_sha": "e" * 40}
ATTEMPT = {"dispatch_head_ref": "head", "dispatch_base_ref": "main", "pr_number": 73}
# The item when the poll begins, and the request that the watcher makes for it.
STARTED, STOPPED = ({"dispatch_status": "dispatched"}, ISSUE), ({"dispatch_status": "failed"}, ISSUE)
PROOF = {"dispatch_status": "escalated", **ATTEMPT}, PULLS
EARLIER = {"dispatch_status": "completed", **ATTEMPT}, f"{PULLS}/73"


async def _closed(team, values):  # noqa: F811
    """An item of a team with a milestone. Its issue was closed, so the list does not have it."""
    await team.change(AgentTeamPreset, team.ids.preset, backlog_milestone="V1")
    team.github.answers |= {PULLS: [PULL], f"{PULLS}/73": PULL, ISSUE: {
        **team.github.issue(1), "state": "closed", "milestone": {"number": 1, "title": "V1"}}}
    return await team.add(1, **values)


def _during(team, values, request_path, change):  # noqa: F811
    """Change something during the request of the watcher. The gate reads the issue of a stopped item before that."""
    async def next_time():
        team.github.during[request_path] = change

    team.github.during[request_path] = next_time if (values, request_path) == STOPPED else change


@pytest.mark.parametrize("gated", [True, False], ids=["gated", "no-gate"])
@pytest.mark.parametrize("values, request_path, outcomes", [
    pytest.param(*STARTED, ["unknown"], id="started"), pytest.param(*STOPPED, ["unknown"], id="stopped"),
    pytest.param(*PROOF, ["closed_without_delivery"], id="proof"),
    pytest.param(*EARLIER, ["unknown", "delivered"], id="earlier-attempt")])
async def test_no_request_inside_a_transaction(team, values, request_path, outcomes, gated):  # noqa: F811
    item = await _closed(team, values)
    if len(outcomes) == 2:
        team.github.answers[request_path] = MERGED
        async with team.store.begin() as db:
            attempt = f"item:{item}:launch:None:revision:None"
            await audit.record_delivery_fact(
                db, item_id=item, scope_id=team.ids.scope, delivery_outcome="unknown", completion_kind="closed_unproven",
                fact_source="test", fact_time=None, artifact="Acme/App/pull/73", attempt=attempt, launch_attempt=attempt)

    row = (await team.poll(**({} if gated else {"gate": None})))[1]

    assert request_path in team.github.sent and row.dispatch_status == "completed"
    async with team.store() as db:
        assert list(await db.scalars(select(FactoryAuditEvent.delivery_outcome).where(
            FactoryAuditEvent.event_kind == "delivery_evidence").order_by(FactoryAuditEvent.id))) == outcomes


@pytest.mark.parametrize("values, request_path", [STARTED, STOPPED, PROOF], ids=["started", "stopped", "proof"])
async def test_item_that_changed_during_the_request_keeps_its_state(team, values, request_path):  # noqa: F811
    item = await _closed(team, values)
    if (values, request_path) == STARTED:  # An escalation has no condition of its own, as the completion has.
        team.github.answers[ISSUE] |= {"state": "open", "labels": []}
    _during(team, values, request_path, lambda: team.change(GithubWorkItem, item, dispatch_status="merged"))

    row = (await team.poll())[1]

    assert request_path in team.github.sent and not team.github.during and row.dispatch_status == "merged"


@pytest.mark.parametrize("model, change", [
    (TeamGithubScope, {"repo_name": "Other"}), (TeamGithubScope, {"dispatch_label": "other"}),
    (AgentTeamPreset, {"backlog_milestone": "V2"})], ids=["repository", "label", "milestone"])
@pytest.mark.parametrize("values, request_path, pull", [(*STARTED, PULL), (*STOPPED, PULL), (*PROOF, PULL), (
    *PROOF, {**PULL, "state": "open"})], ids=["started", "stopped", "proof", "no-proof"])
async def test_scope_that_changed_during_the_request_changes_no_item(  # noqa: F811
        team, values, request_path, pull, model, change):
    """The second item is in the list, with a milestone that only the old settings refuse."""
    await _closed(team, values)
    team.github.answers[PULLS] = [pull]
    await team.add(2, dispatch_status="escalated")
    team.github.listed = {2: []}
    team.github.changes[2]["milestone"] = {"number": 2, "title": "V2"}
    before = await team.seen()
    row_id = team.ids.scope if model is TeamGithubScope else team.ids.preset
    _during(team, values, request_path, lambda: team.change(model, row_id, **change))

    rows = await team.poll()

    assert request_path in team.github.sent and not team.github.during and rows == before


@pytest.mark.parametrize("failing", ["withdrawal", "started"])
async def test_reloaded_scope_does_not_make_an_old_answer_current(team, monkeypatch, failing):  # noqa: F811
    """The repository changes, and then a failure loads the scope again. The items belong to the old repository."""
    await _closed(team, STARTED[0])
    for number, status in ((2, "dispatched"), (3, "escalated")):
        await team.add(number, dispatch_status=status)
        team.github.answers[f"{ISSUES}/{number}"] = {**team.github.answers[ISSUE], "number": number}
        team.github.answers[f"/repos/Acme/Other/issues/{number}"] = team.github.answers[f"{ISSUES}/{number}"]
    before = await team.seen()

    async def withdraw(db, scope, _ready):
        await team.change(TeamGithubScope, team.ids.scope, repo_name="Other")
        await db.refresh(scope)

    async def complete(*_args, **_options):
        await team.change(TeamGithubScope, team.ids.scope, repo_name="Other")
        monkeypatch.undo()
        raise RuntimeError

    if failing == "withdrawal":
        monkeypatch.setattr(watcher_module, "withdraw_absent", withdraw)
    else:
        monkeypatch.setattr(github_watcher_service, "_complete_and_notify", complete)

    assert await team.poll() == before


async def test_escalation_is_saved_before_the_next_item(team, monkeypatch):  # noqa: F811
    """Its notice fails. Then the next item fails, and that takes back everything that is not saved."""
    for number in (1, 2):
        await team.add(number, dispatch_status="dispatched")
        team.github.answers[f"{ISSUES}/{number}"] = {
            **team.github.issue(number, labels=()), "state": "open" if number == 1 else "closed"}
    failing = AsyncMock(side_effect=RuntimeError)
    monkeypatch.setattr(github_dispatch_service, "_send_escalation_notice", failing)
    monkeypatch.setattr(github_watcher_service, "_complete_and_notify", failing)

    rows = await team.poll()

    assert failing.await_count == 2 and rows[2].dispatch_status == "dispatched"
    assert (rows[1].dispatch_status, rows[1].escalation_reason) == ("escalated", "dispatch_label_removed")


async def test_item_that_a_faster_poll_writes_after_the_check_stays(team, monkeypatch, caplog):  # noqa: F811
    """The answer of the late poll has the same second as the item. Its write asks again which of the two is newer."""
    await team.change(AgentTeamPreset, team.ids.preset, backlog_milestone="V1")
    second = datetime.fromisoformat(team.github.issue(1)["updated_at"]).replace(tzinfo=None)
    item = await team.add(1, github_updated_at=second, updated_at=second)
    team.github.listed = {1: []}
    team.github.changes[1]["milestone"] = {"number": 2, "title": "V2"}
    end_stopped_item = ending.end_stopped_item

    async def after_the_faster_poll(db, *args, **options):
        await db.commit()  # the check is over
        await team.change(GithubWorkItem, item, updated_at=datetime.utcnow())
        return await end_stopped_item(db, *args, **options)

    async def poll():
        async with team.store() as db:
            await github_watcher_service.poll_scope(
                db, await db.get(TeamGithubScope, team.ids.scope), team.github.client, dependencies=team.github.gate)
        return (await team.seen())[1].dispatch_status

    monkeypatch.setattr(ending, "end_stopped_item", after_the_faster_poll)
    assert await poll() == "pending" and "end_stopped_item_context_changed" in caplog.text

    monkeypatch.setattr(ending, "end_stopped_item", end_stopped_item)
    assert await poll() == "cancelled"
