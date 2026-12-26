"""DP-D10b (#2700): the decision is made again in the transaction that stores the brief.

Each change happens after the claim and before the Mail, in a whole round of the scheduler with a gate.
Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.models.database import AgentTeamPreset, AgentTeamSlot, GithubWorkItem, GithubWorkspace, MailMessage, TeamGithubScope
from app.services import dependency_facts, dependency_gate, github_coordination_service
from app.services.agent_mail_service import agent_mail_service
from app.services.dependency_rules import BaseTarget
from app.services.github_dispatch_scheduler import GithubDispatchScheduler
from app.services.github_dispatch_service import github_dispatch_service
from tests.agent_teams.test_delivery_records import JANUARY, _item, _merge
from tests.agent_teams.test_dependency_poll import AREA, ISSUES, MARK, READY, reason, team  # noqa: F401 - with the fixture
from tests.agent_teams.test_dependency_start_check import other_team
from tests.agent_teams.test_dependency_start_dispatch import lease
from tests.agent_teams.test_github_dispatch_service import (  # noqa: F401 - the fixtures
    host_has_enough_memory, no_discovered_panes,
)
from tests.agent_teams.test_repository_identity import store  # noqa: F401 - the fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

TARGET = BaseTarget("Acme/App", 1, "main", "e" * 40)
FIRST, NEWER = "a" * 40, "b" * 40


@pytest.fixture
def start(team, monkeypatch):  # noqa: F811
    """Run one round in which ``change`` happens directly before the first brief is stored."""
    store_assignment = github_dispatch_service.store_assignment

    async def run(change=None, *, gate=team.github.gate):
        changes = [change] if change else []

        async def store_after_the_change(*args, **options):
            if changes:
                await changes.pop()(*args, **options)
            await store_assignment(*args, **options)

        monkeypatch.setattr(github_dispatch_service, "store_assignment", store_after_the_change)
        launcher = AsyncMock(return_value=SimpleNamespace(
            launch_id=None, items=[SimpleNamespace(status="created", error=None, tmux_target=None)]))
        scheduler = GithubDispatchScheduler(
            verification=SimpleNamespace(process_scope=AsyncMock()), **({"dependencies": gate} if gate else {}))
        async with team.store() as db:
            team.github.db = db if gate else None  # a request inside a transaction fails
            await scheduler.run_repo_once(db, "Acme", "App", client=team.github.client, launcher=launcher)
        assert not changes, "nothing was claimed"
        async with team.store() as db:
            subjects = (await db.scalars(select(MailMessage.subject).order_by(MailMessage.id))).all()
        briefs = [int(subject.rsplit("#", 1)[1]) for subject in subjects if subject.startswith("Autonomous dispatch")]
        return SimpleNamespace(rows=await team.seen(), briefs=briefs, launches=launcher.await_count)

    return run


@pytest.fixture
def refused(team, start):  # noqa: F811
    """Change something before the brief of issue 1. Nothing goes out, and builder and workspace are free."""
    async def run(change, *, held=None):
        found = await start(change)
        row = found.rows[1]
        assert (found.briefs, found.launches, row.first_brief_at) == ([], 0, None)
        assert (row.dispatch_status, row.pending_reason, row.owner_slot_id, row.dispatch_nonce) == (
            "pending", None, None, None)
        assert (reason(row), row.dependency_hold and row.dependency_hold["source"]) == (held, held and "assignment")
        return row

    return run


def setting(team, model, row_id, **values):  # noqa: F811
    async def change(*_args, **_options):
        await team.change(model, row_id, **values)

    return change


async def test_unchanged_item_starts(team, start):  # noqa: F811
    team.github.listed = {1: [team.blocker(40, "CLOSED", "COMPLETED")]}

    found = await start()

    assert (found.rows[1].dispatch_status, found.briefs, found.launches) == ("dispatched", [1], 1)
    assert found.rows[1].first_brief_at and found.rows[1].brief_message_id


async def test_another_team_starts_the_blocker(team, refused):  # noqa: F811
    team.github.listed = {1: [team.blocker(40, "CLOSED", "COMPLETED")]}

    async def change(*_args, **_options):
        await _item(team.store, status="dispatched")

    await refused(change, held="blocked")
    assert await lease(team) == (None, None)


async def test_newer_delivery_to_another_branch(team, refused):  # noqa: F811
    """The first delivery is in the base branch. Nobody has compared the second one with it."""
    blocker = await _item(team.store, pull=7, status="merged")
    await _merge(team.store, blocker, 7, at=JANUARY, commit=FIRST)
    dependency_facts._COMPARED[dependency_facts._pair(TARGET, FIRST)] = True
    team.github.listed = {1: [team.blocker(40, "CLOSED", "COMPLETED")]}

    async def change(*_args, **_options):
        await _merge(team.store, await _item(team.store, pull=8, status="merged"), 8, commit=NEWER)

    await refused(change, held="merge_unproven")


@pytest.mark.parametrize("before", [None, MARK], ids=["set", "changed"])
async def test_mark_is_set_or_changed(team, refused, before):  # noqa: F811
    after = {**MARK, "audit_event_id": 8}
    item = await team.add(1, attention_disposition=before)
    await team.add(5, dispatch_status="merged")
    team.github.listed = {1: []}
    team.github.answers[f"{ISSUES}/5"] = {**team.github.issue(5), "state": "closed", "state_reason": "completed"}

    row = await refused(setting(team, GithubWorkItem, item, attention_disposition=after))

    assert row.attention_disposition == after


async def test_team_is_paused(team, refused):  # noqa: F811
    team.github.listed = {1: []}
    await refused(setting(team, AgentTeamPreset, team.ids.preset, dispatch_paused=True))


@pytest.mark.parametrize("values", [
    {"base_ref": "origin/next"}, {"repo_name": "Other"}, {"dispatch_label": "other"}], ids=lambda values: next(iter(values)))
async def test_base_branch_setting_changes(team, refused, values):  # noqa: F811
    team.github.listed = {1: []}
    await refused(setting(team, TeamGithubScope, team.ids.scope, **values))


@pytest.mark.parametrize("change", ["leaves", "shared"])
async def test_milestone_route_changes(team, refused, change):  # noqa: F811
    """The team gets another milestone, or a second team gets the same one."""
    await team.change(AgentTeamPreset, team.ids.preset, backlog_milestone="v2")
    team.github.listed = {1: []}
    team.github.changes[1]["milestone"] = {"number": 2, "title": "v2"}

    async def share(*_args, **_options):
        await other_team(team, "v2")

    await refused(share if change == "shared" else
                  setting(team, AgentTeamPreset, team.ids.preset, backlog_milestone="v3"))


@pytest.mark.parametrize("change", ["token", "released", "other-item"])
async def test_lease_changes(team, refused, change):  # noqa: F811
    """The lease of another item stays as it is."""
    team.github.listed = {1: []}
    other = await _item(team.store, number=9, status="failed")

    await refused(setting(team, GithubWorkspace, team.ids.workspace, **{
        "token": {"lease_token": "later"}, "released": {"leased_item_id": None, "leased_at": None, "lease_token": None},
        "other-item": {"leased_item_id": other, "lease_token": "later"}}[change]))

    assert await lease(team) == ((other, "later") if change == "other-item" else (None, None))


@pytest.mark.parametrize("change", ["builder", "leader", "difficulty"])
async def test_conditions_of_the_start_stay(team, refused, change):  # noqa: F811
    team.github.listed = {1: []}
    item = await team.add(1)
    await team.change(AgentTeamSlot, team.ids.builder, capability_tier="medium")
    await refused(setting(team, GithubWorkItem, item, issue_difficulty="high") if change == "difficulty" else
                  setting(team, AgentTeamSlot, getattr(team.ids, change), enabled=False))


async def test_operator_hold_releases_nothing(team, start, monkeypatch):  # noqa: F811
    team.github.listed = {1: []}

    async def change(*_args, **_options):
        monkeypatch.setattr(github_coordination_service, "hold_code", lambda: "operator_hold")

    found = await start(change)

    row = found.rows[1]
    assert (found.briefs, found.launches, row.dispatch_status, row.first_brief_at) == ([], 0, "pending", None)
    assert row.dispatch_nonce and row.owner_slot_id == team.ids.builder
    assert (await lease(team)).leased_item_id == row.id


async def test_refusal_sends_no_mail_and_starts_no_session(team, start):  # noqa: F811
    """The next item takes the builder and the workspace in the same round."""
    team.github.listed = {1: [team.blocker(40, "CLOSED", "COMPLETED")], 2: []}

    async def change(*_args, **_options):
        await _item(team.store, status="dispatched")

    found = await start(change)

    assert (found.briefs, found.launches) == ([2], 1)
    assert (found.rows[1].dispatch_status, found.rows[1].owner_slot_id) == ("pending", None)
    assert (found.rows[2].dispatch_status, found.rows[2].owner_slot_id) == ("dispatched", team.ids.builder)
    assert (await lease(team)).leased_item_id == found.rows[2].id


async def test_facts_that_cannot_be_read_again_refuse(team, start, monkeypatch, caplog):  # noqa: F811
    team.github.listed = {1: [team.blocker(40, "CLOSED", "COMPLETED")]}

    async def change(*_args, **_options):
        monkeypatch.setattr(dependency_gate, "load_facts", AsyncMock(side_effect=KeyError("private text")))

    found = await start(change)

    row = found.rows[1]
    assert (found.briefs, found.launches, row.dispatch_status, row.pending_reason) == ([], 0, "pending", "brief_not_stored")
    assert await lease(team) == (None, None) and "private text" not in caplog.text


@pytest.mark.parametrize("change", ["pause", "marked-issue", "mark"])
async def test_migrated_started_mark_is_refused_at_the_assignment(team, start, change):  # noqa: F811
    """The poll and the start check let the item go. It keeps its mark, and its attempt: its work can still exist."""
    await team.reserve(1)
    item = (await team.seen())[1].id
    await team.add(5, dispatch_status="merged")
    await team.change(GithubWorkItem, item, first_brief_at=JANUARY, attention_disposition=MARK)
    newer = {**MARK, "audit_event_id": 8}
    team.github.listed = {1: []}
    team.github.answers[f"{ISSUES}/5"] = {**team.github.issue(5), "state": "closed", "state_reason": "completed"}

    async def restart(*_args, **_options):
        await _item(team.store, number=5, status="dispatched")

    found = await start({
        "pause": setting(team, AgentTeamPreset, team.ids.preset, dispatch_paused=True), "marked-issue": restart,
        "mark": setting(team, GithubWorkItem, item, attention_disposition=newer)}[change])

    row = found.rows[1]
    assert (found.briefs, found.launches, row.dispatch_status, row.first_brief_at) == ([], 0, "pending", JANUARY)
    assert (row.dispatch_nonce, row.owner_slot_id, await lease(team)) == ("nonce", team.ids.builder, (item, "lease"))
    assert (reason(row), row.dependency_hold and row.dependency_hold["source"]) == (
        ("blocked", "assignment") if change == "marked-issue" else (None, None))
    assert row.attention_disposition == (newer if change == "mark" else MARK)


@pytest.mark.parametrize("change", ["pause", "unreadable"])
async def test_stored_brief_is_not_launched_after_a_change(team, start, monkeypatch, change):  # noqa: F811
    """A prepared retry has its Mail already. It still needs the decision, and it keeps its attempt."""
    team.github.listed = {1: [team.blocker(40, "CLOSED", "COMPLETED")]}
    before = (await start()).rows[1]
    await team.change(GithubWorkItem, before.id, dispatch_status="pending")
    before_lease = await lease(team)

    async def unreadable(*_args, **_options):
        monkeypatch.setattr(dependency_gate, "load_facts", AsyncMock(side_effect=KeyError("private text")))

    found = await start(unreadable if change == "unreadable" else
                        setting(team, AgentTeamPreset, team.ids.preset, dispatch_paused=True))

    row = found.rows[1]
    assert (found.briefs, found.launches, row.dispatch_status) == ([1], 0, "pending")
    assert (row.dispatch_nonce, row.owner_slot_id, row.first_brief_at) == (
        before.dispatch_nonce, before.owner_slot_id, before.first_brief_at)
    assert await lease(team) == before_lease


@pytest.mark.parametrize("started", [None, JANUARY], ids=["unstarted", "started"])
async def test_two_controllers_store_one_brief(team, start, started):  # noqa: F811
    """The second one waits for the first, and then finds its brief. The first brief has taken the mark away."""
    team.github.listed = {1: [team.blocker(40, "CLOSED", "COMPLETED")]}
    team.github.answers[f"{ISSUES}/5"] = {**team.github.issue(5), "state": "closed", "state_reason": "completed"}
    await team.add(1, first_brief_at=started, attention_disposition=MARK)

    async def change(_db, item, **options):
        async with team.store() as db:
            await github_dispatch_service.__class__.store_assignment(
                github_dispatch_service, db, await db.get(GithubWorkItem, item.id), **options)

    found = await start(change)

    assert (found.briefs, found.launches, found.rows[1].dispatch_status) == ([1], 1, "dispatched")


async def test_no_request_under_the_lock(team, start, monkeypatch):  # noqa: F811
    """Any request inside a transaction fails the round. A pause after the decision waits until the brief is stored."""
    team.github.listed = {1: [team.blocker(40, "CLOSED", "COMPLETED")]}
    decide, send, seen, tasks = dependency_gate.decide_again, agent_mail_service.send_message, [], []

    async def decide_again(db, *args, **options):
        decision = await decide(db, *args, **options)
        tasks.append(asyncio.create_task(team.change(AgentTeamPreset, team.ids.preset, dispatch_paused=True)))
        seen.append((db.sync_session.get_transaction(), len(team.github.sent)))
        return decision

    async def send_message(db, *args, **options):
        if options.get("delivery_key"):
            await asyncio.wait(tasks, timeout=0.3)
            assert not tasks[0].done()
            seen.append((db.sync_session.get_transaction(), len(team.github.sent)))
        return await send(db, *args, **options)

    monkeypatch.setattr(dependency_gate, "decide_again", decide_again)
    monkeypatch.setattr(agent_mail_service, "send_message", send_message)

    found = await start()
    await asyncio.wait_for(tasks[0], 30)

    assert seen[0] == seen[1] and seen[0][0] is not None
    assert (found.briefs, found.launches) == ([1], 1)


async def test_without_a_gate_nothing_is_decided_again(team, start):  # noqa: F811
    await team.add(1)
    team.github.listed = {1: []}

    found = await start(setting(team, AgentTeamPreset, team.ids.preset, dispatch_paused=True), gate=None)

    assert (found.briefs, found.launches) == ([1], 1)
