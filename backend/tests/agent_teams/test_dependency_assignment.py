"""DP-D10b (#2700): the decision is made again in the transaction that stores the brief.

Each change happens after the claim and before the Mail, in a whole round of the scheduler with a gate.
Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
import asyncio
from contextlib import suppress
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.models.database import AgentTeamPreset, AgentTeamSlot, GithubWorkItem, GithubWorkspace, MailMessage, TeamGithubScope
from app.services import dependency_facts, dependency_gate, github_coordination_service, host_settings
from app.services.agent_mail_service import agent_mail_service
from app.services.dependency_rules import BaseTarget
from app.services.github_dispatch_scheduler import GithubDispatchScheduler
from app.services.github_dispatch_service import github_dispatch_service
from app.services.github_workspace_service import github_workspace_service
from tests.agent_teams.test_delivery_records import JANUARY, _item, _merge
from tests.agent_teams.test_dependency_poll import AREA, ISSUES, MARK, READY, STAGES, reason, team  # noqa: F401 - with the fixture
from tests.agent_teams.test_dependency_start_check import other_team
from tests.agent_teams.test_dependency_start_dispatch import lease
from tests.agent_teams.test_github_dispatch_service import (  # noqa: F401 - the fixtures
    host_has_enough_memory, no_discovered_panes,
)
from tests.agent_teams.test_repository_identity import store  # noqa: F401 - the fixture
from tests.test_host_levels import CRITICAL, WARNING, clock, disk, unknown, watch  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

TARGET = BaseTarget("Acme/App", 1, "main", "e" * 40)
FIRST, NEWER = "a" * 40, "b" * 40


@pytest.fixture
def start(team, monkeypatch):  # noqa: F811
    """Run one round in which ``change`` happens directly before the first brief is stored."""
    store_assignment = github_dispatch_service.store_assignment

    async def run(change=None):
        changes = [change] if change else []

        async def store_after_the_change(*args, **options):
            if changes:
                await changes.pop()(*args, **options)
            await store_assignment(*args, **options)

        monkeypatch.setattr(github_dispatch_service, "store_assignment", store_after_the_change)
        launcher = AsyncMock(return_value=SimpleNamespace(
            launch_id=None, items=[SimpleNamespace(status="created", error=None, tmux_target=None)]))
        scheduler = GithubDispatchScheduler(verification=SimpleNamespace(process_scope=AsyncMock()))
        async with team.store() as db:
            team.github.db = db  # a request inside a transaction fails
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
    {"base_ref": "origin/next"}, {"repo_name": "Other"}, {"dispatch_label": "other"},
    {"other_ready_labels": ["other-ready"]}], ids=lambda values: next(iter(values)))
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


# #3444: exercise the real in-memory levels without ever storing their readings.
@pytest.fixture
def host_watch(watch, monkeypatch):
    monkeypatch.setattr("app.services.github_dispatch_service.host_levels", watch, raising=False)
    return watch


async def test_host_hold_queues_and_recovers(team, start, host_watch):
    await team.reserve(1)
    team.github.listed = {1: []}
    host_watch.read(disk(**CRITICAL))
    row = (await team.poll())[1]
    assert (row.dispatch_status, row.pending_reason, row.owner_slot_id, row.first_brief_at) == (
        "pending", "queued_low_disk", None, None)
    assert (await lease(team)) == (None, None)
    assert team.stages == STAGES
    host_watch.read(unknown())
    assert (await start()).launches == 0
    for _ in range(5):
        host_watch.read(disk())
    waiting = await start()
    assert waiting.launches == 0 and waiting.rows[1].pending_reason == "queued_low_disk"
    host_watch.read(disk())  # five better minutes after the first healthy reading
    found = await start()
    assert (found.rows[1].dispatch_status, found.briefs, found.launches) == ("dispatched", [1], 1)
    acquired = await lease(team)
    assert acquired.leased_item_id == found.rows[1].id
    assert (await start()).briefs == [1] and await lease(team) == acquired


@pytest.mark.parametrize("reading", ["warning", "unknown", "disabled"])
async def test_host_warning_or_unknown_does_not_hold(team, start, host_watch, monkeypatch, reading):
    team.github.listed = {1: []}
    if reading == "disabled":
        monkeypatch.setattr(host_settings, "_overrides", {"hold_free_space": False})
    host_watch.read(unknown() if reading == "unknown" else disk(**(WARNING if reading == "warning" else CRITICAL)))
    found = await start()
    assert (found.rows[1].dispatch_status, found.briefs, found.launches) == ("dispatched", [1], 1)


async def test_host_restore_waits(team, start, host_watch):
    team.github.listed = {1: []}
    host_watch._restoring = True
    found = await start()
    assert not host_watch.holds().held
    assert (found.rows[1].dispatch_status, found.rows[1].pending_reason, found.briefs, found.launches) == (
        "pending", "queued_low_disk", [], 0)
    host_watch._end_restoring()
    assert (await start()).briefs == [1]


async def test_host_restore_note_clears_on_other_wait(team, start, host_watch, monkeypatch):
    team.github.listed = {1: []}
    host_watch._restoring = True
    row = (await start()).rows[1]
    assert row.pending_reason == "queued_low_disk" and row.status_note == "Restoring host holds"
    host_watch._end_restoring()
    monkeypatch.setattr(github_dispatch_service, "scope_active_count", AsyncMock(return_value=100))
    row = (await start()).rows[1]
    assert (row.pending_reason, row.status_note) == ("queued_repo_cap", None)


@pytest.mark.parametrize("signal", ["disk", "memory", "restoring"])
@pytest.mark.parametrize("phase", ["github", "workspace", "brief", "staged-mail"])
async def test_host_hold_during_first_start(team, start, host_watch, monkeypatch, signal, phase):
    team.github.listed = {1: []}
    memory = 999_999
    fired = False
    monkeypatch.setattr(github_dispatch_service, "_available_memory_mb", lambda: memory)
    wakes = AsyncMock(return_value=[])
    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", wakes)

    async def hold(*_args, **_kwargs):
        nonlocal fired, memory
        if not fired:
            fired = True
            if signal == "disk":
                host_watch.read(disk(**CRITICAL))
            elif signal == "restoring":
                host_watch._restoring = True
            else:
                memory = 1

    if phase == "github":
        team.github.during[f"{ISSUES}/1"] = hold
    elif phase == "workspace":
        configure = github_workspace_service.configure_dispatch_worktree

        async def prepare(*args, **kwargs):
            await configure(*args, **kwargs)
            await hold()

        monkeypatch.setattr(github_workspace_service, "configure_dispatch_worktree", prepare)
    elif phase == "staged-mail":
        send = agent_mail_service.send_message

        async def staged(db, request, **kwargs):
            message = await send(db, request, **kwargs)
            if request.subject == "Autonomous dispatch: issue #1":
                assert not kwargs["commit"]
                await hold()
            return message

        monkeypatch.setattr(agent_mail_service, "send_message", staged)
    found = await start(hold if phase == "brief" else None)
    row = found.rows[1]
    assert fired
    assert (row.dispatch_status, row.pending_reason, row.first_brief_at, row.brief_message_id) == (
        "pending", "queued_low_memory" if signal == "memory" else "queued_low_disk", None, None)
    if signal == "restoring":
        assert row.status_note == "Restoring host holds" and not host_watch.holds().held
    assert (row.owner_slot_id, row.dispatch_nonce, await lease(team)) == (None, None, (None, None))
    assert (found.briefs, found.launches) == ([], 0)
    assert not any("Autonomous dispatch: issue #1" in call.kwargs.get("nudge_prompt", "") for call in wakes.call_args_list)
    memory = 999_999
    if signal == "restoring":
        host_watch._end_restoring()
    for _ in range(6):
        host_watch.read(disk())
    found = await start()
    assert (found.rows[1].dispatch_status, found.briefs, found.launches) == ("dispatched", [1], 1)
    assert (await lease(team)).leased_item_id == found.rows[1].id
    assert (await start()).briefs == [1]
    assert sum("Autonomous dispatch: issue #1" in call.kwargs.get("nudge_prompt", "") for call in wakes.call_args_list) == 1


async def test_host_hold_keeps_started_reservation(team, start, host_watch):
    team.github.listed = {1: []}
    before = (await start()).rows[1]
    acquisition = await lease(team)
    host_watch.read(disk(**CRITICAL))
    await team.change(GithubWorkItem, before.id, dispatch_status="pending")
    found = await start()
    row = found.rows[1]
    assert (row.dispatch_status, row.dispatch_nonce, row.first_brief_at, found.briefs) == (
        "dispatched", before.dispatch_nonce, before.first_brief_at, [1])
    assert await lease(team) == acquisition


async def test_host_hold_survives_failed_queue_write(team, host_watch, monkeypatch):
    from sqlalchemy.exc import OperationalError
    from app.services import unstarted_release

    team.github.listed = {1: []}
    host_watch.read(disk(**CRITICAL))
    monkeypatch.setattr(unstarted_release, "release_unstarted", AsyncMock(
        side_effect=OperationalError("UPDATE", {}, Exception("synthetic database write failure"))))
    row = (await team.poll())[1]
    assert row.dispatch_status == "pending" and row.first_brief_at is None
    assert team.stages == STAGES
    assert await lease(team) == (None, None)


@pytest.mark.parametrize("reason", ["disk", "disabled_builder"])
@pytest.mark.parametrize("failures", [1, 3])
async def test_abandoned_claim_is_released_before_it_starts(team, start, host_watch, monkeypatch, reason, failures):
    from sqlalchemy.exc import OperationalError

    team.github.listed = {1: []}
    revoke = github_workspace_service.revoke_push_token
    failed = 0

    async def fail_release(*args, **kwargs):
        nonlocal failed
        if failed < failures:
            failed += 1
            raise OperationalError("UPDATE", {}, Exception("synthetic database write failure"))
        return await revoke(*args, **kwargs)

    async def refuse(*_args, **_kwargs):
        if reason == "disk":
            host_watch.read(disk(**CRITICAL))
        else:
            await team.change(AgentTeamSlot, team.ids.builder, enabled=False)

    monkeypatch.setattr(github_workspace_service, "revoke_push_token", fail_release)
    found = await start(refuse)
    item = found.rows[1]
    acquired = await lease(team)
    assert (item.dispatch_status, item.first_brief_at, found.briefs, found.launches) == ("dispatched", None, [], 0)
    assert acquired.leased_item_id == item.id and acquired.lease_token
    for _ in range(6):
        host_watch.read(disk())
    await team.change(AgentTeamSlot, team.ids.builder, enabled=True)
    for _ in range(failures - 1):
        found = await start()
        assert (found.rows[1].dispatch_status, found.briefs, found.launches, await lease(team)) == (
            "dispatched", [], 0, acquired)
    found = await start()
    assert (failed, found.rows[1].dispatch_status, found.rows[1].owner_slot_id, found.briefs, found.launches) == (
        failures, "pending", None, [], 0)
    assert await lease(team) == (None, None)
    found = await start()
    assert (found.rows[1].dispatch_status, found.briefs, found.launches) == ("dispatched", [1], 1)
    found = await start()
    assert (found.briefs, found.launches) == ([1], 0)


@pytest.mark.parametrize("cancelled", [False, True])
async def test_recovery_keeps_live_start(team, start, monkeypatch, cancelled):
    team.github.listed = {1: []}

    async def another_round(*_args, **_kwargs):
        acquired = await lease(team)
        async with team.store() as db:
            scope = await db.get(TeamGithubScope, team.ids.scope)
            assert await github_dispatch_service._recover_unbriefed_claims(db, scope) == []
        row = (await team.seen())[1]
        assert (row.dispatch_status, row.first_brief_at, acquired.leased_item_id, await lease(team)) == (
            "dispatched", None, row.id, acquired)

    if cancelled:
        entered, finish = Event(), Event()

        def worker(*_args):
            entered.set()
            assert finish.wait(15)

        monkeypatch.setattr(github_workspace_service, "_group_access_helper", worker)
        monkeypatch.setattr(github_workspace_service, "reset_workspace",
                            lambda _db, scope, workspace: github_workspace_service._restore_group_access(workspace, scope, (1, 1)))
        monkeypatch.setattr(github_workspace_service, "_group_access_workers", {})
        running = asyncio.create_task(start())
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            running.cancel()
            done, _ = await asyncio.wait({running}, timeout=3)
            assert running in done
            with pytest.raises(asyncio.CancelledError):
                running.result()
            work = next(iter(github_workspace_service._group_access_workers.values()))
            await another_round()
            assert not work.done()
        finally:
            finish.set()
            with suppress(asyncio.CancelledError):
                await running
            await asyncio.gather(*github_workspace_service._group_access_workers.values(), return_exceptions=True)
        found = await start()
        assert (found.rows[1].dispatch_status, found.briefs, await lease(team)) == ("pending", [], (None, None))
    found = await start(None if cancelled else another_round)
    assert (found.rows[1].dispatch_status, found.briefs, found.launches) == ("dispatched", [1], 1)


async def test_hung_acquisition_ends_round_and_quarantines_claim(team, start, monkeypatch):
    from app.services import github_dispatch_scheduler as scheduler_module, github_dispatch_service as dispatch_module
    from app.services.operations_health_service import operations_health_service
    from tests.agent_teams.test_dispatch_round_limit import _ends, _scheduler

    team.github.listed = {1: []}
    gate = asyncio.Event()
    reset = github_workspace_service.reset_workspace

    async def hang(*_args):
        for _ in range(2):  # the scheduler must send cancellation through the acquisition again
            with suppress(asyncio.CancelledError):
                await gate.wait()
        await gate.wait()

    monkeypatch.setattr(github_workspace_service, "reset_workspace", hang)
    monkeypatch.setattr(scheduler_module, "AsyncSessionLocal", team.store)
    monkeypatch.setattr(scheduler_module, "ROUND_LIMIT_SECONDS", 2)
    monkeypatch.setattr(scheduler_module, "CANCEL_AGAIN_SECONDS", 0.1)
    monkeypatch.setattr(operations_health_service, "record_poll_success", AsyncMock())
    scheduler = _scheduler(monkeypatch, [lambda _db: start()] * 2)
    try:
        with pytest.raises(TimeoutError):
            await _ends(scheduler._run_within_limit("Acme", "App"), seconds=6)
    finally:
        gate.set()
    row, acquired = (await team.seen())[1], await lease(team)
    assert row.dispatch_status == "dispatched" and row.first_brief_at is None and acquired.leased_item_id == row.id
    monkeypatch.setattr(github_workspace_service, "reset_workspace", reset)
    monkeypatch.setattr(scheduler_module, "ROUND_LIMIT_SECONDS", 30)
    await _ends(scheduler._run_within_limit("Acme", "App"))
    row = (await team.seen())[1]
    assert (row.dispatch_status, row.first_brief_at, await lease(team)) == ("dispatched", None, acquired)
    clock = dispatch_module.monotonic
    monkeypatch.setattr(dispatch_module, "monotonic", lambda: clock() + 4 * 3600 + 1)
    found = await start()
    assert (found.rows[1].dispatch_status, found.briefs, await lease(team)) == ("pending", [], (None, None))
    found = await start()
    assert (found.briefs, found.launches) == ([1], 1)


@pytest.mark.parametrize("change", ["lease", "brief", "unknown", "hold"])
async def test_recovery_leaves_changed_or_unknown_claim(team, start, monkeypatch, change):
    from sqlalchemy.exc import OperationalError
    from app.services import start_evidence

    team.github.listed = {1: []}
    revoke = github_workspace_service.revoke_push_token
    monkeypatch.setattr(github_workspace_service, "revoke_push_token", AsyncMock(
        side_effect=OperationalError("UPDATE", {}, Exception("synthetic database write failure"))))
    found = await start(setting(team, AgentTeamSlot, team.ids.builder, enabled=False))
    item = found.rows[1]
    acquired = await lease(team)
    assert (item.dispatch_status, item.first_brief_at, found.briefs) == ("dispatched", None, [])
    monkeypatch.setattr(github_workspace_service, "revoke_push_token", revoke)
    held = False
    if change == "hold":
        monkeypatch.setattr(github_coordination_service, "hold_code", lambda: "operator_hold" if held else None)

    read = start_evidence.read_start_evidence

    async def read_then_change(db):
        nonlocal held
        evidence = await read(db)
        await db.commit()
        if change == "lease":
            await team.change(GithubWorkspace, team.ids.workspace, lease_token="replacement")
        elif change == "brief":
            await team.change(GithubWorkItem, item.id, first_brief_at=JANUARY)
        elif change == "unknown":
            await team.change(GithubWorkItem, item.id, unstarted_attempt=None)
        else:
            held = True
        return evidence

    monkeypatch.setattr(start_evidence, "read_start_evidence", read_then_change)
    found = await start()
    assert (found.rows[1].dispatch_status, found.briefs, found.launches) == ("dispatched", [], 0)
    assert await lease(team) == (acquired.leased_item_id, "replacement" if change == "lease" else acquired.lease_token)


async def test_host_hold_after_commit_does_not_repeat_or_release_brief(team, start, host_watch, monkeypatch):
    team.github.listed = {1: []}

    async def wake(*args, **kwargs):
        if "Autonomous dispatch: issue #1" in kwargs.get("nudge_prompt", ""):
            host_watch.read(disk(**CRITICAL))
        return []

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", wake)
    found = await start()
    row = found.rows[1]
    assert row.first_brief_at and row.brief_message_id and host_watch.holds().held
    assert (found.briefs, found.launches, row.dispatch_status) == ([1], 1, "dispatched")
    acquired = await lease(team)
    again = await start()
    assert (again.briefs, again.launches, await lease(team)) == ([1], 0, acquired)


async def test_host_hold_with_operator_hold_keeps_reservation(team, start, host_watch, monkeypatch):
    team.github.listed = {1: []}
    send = agent_mail_service.send_message

    async def staged(db, request, **kwargs):
        message = await send(db, request, **kwargs)
        if request.subject == "Autonomous dispatch: issue #1":
            host_watch.read(disk(**CRITICAL))
            monkeypatch.setattr(github_coordination_service, "hold_code", lambda: "operator_hold")
        return message

    monkeypatch.setattr(agent_mail_service, "send_message", staged)
    found = await start()
    row = found.rows[1]
    assert (found.briefs, found.launches, row.dispatch_status, row.first_brief_at) == ([], 0, "pending", None)
    assert row.owner_slot_id == team.ids.builder and row.dispatch_nonce
    assert (await lease(team)).leased_item_id == row.id


@pytest.mark.parametrize("source,phase", [("manual", "selection"), ("automatic", "selection"),
    ("deferred", "selection"), ("resume", "selection"), ("manual", "github"),
    ("manual", "brief"), ("manual", "staged-mail")])
async def test_retry_waits_for_host_hold(team, start, host_watch, monkeypatch, source, phase):
    team.github.listed = {1: []}
    if phase == "selection":
        host_watch.read(disk(**CRITICAL))
    if source == "resume":
        await team.reserve(1)
        item_id = (await team.seen())[1].id
        await team.change(GithubWorkItem, item_id, dispatch_status="escalated",
                          escalation_reason="prepared_owner_unavailable", first_brief_at=JANUARY)
    else:
        item_id = await team.add(1, dispatch_status="escalated", escalation_reason="plan_blocked",
                                 first_brief_at=JANUARY, retry_requested_at=JANUARY if source == "deferred" else None)
    async with team.store() as db:
        item = await db.get(GithubWorkItem, item_id)
        scope = await db.get(TeamGithubScope, item.scope_id)
        if source == "resume":
            slots = (await db.scalars(select(AgentTeamSlot))).all()
            await github_dispatch_service.resume_prepared_attempt(db, item, scope, slots, reassign_to_slot_id=None)
        elif source == "deferred":
            assert await github_dispatch_service.promote_deferred_retries(db, scope) == 1
        else:
            await github_dispatch_service.reset_for_retry(db, item, automatic=source == "automatic")
        await db.commit()

    async def hold(*_args, **_kwargs):
        host_watch.read(disk(**CRITICAL))

    if phase == "github":
        team.github.during[f"{ISSUES}/1"] = hold
    elif phase == "staged-mail":
        send = agent_mail_service.send_message

        async def staged(db, request, **kwargs):
            message = await send(db, request, **kwargs)
            if request.subject == "Autonomous dispatch: issue #1" and not host_watch.holds().held:
                await hold()
            return message

        monkeypatch.setattr(agent_mail_service, "send_message", staged)
    found = await start(hold if phase == "brief" else None)
    row = found.rows[1]
    assert (row.dispatch_status, row.pending_reason, row.first_brief_at, found.briefs, found.launches) == (
        "pending", "queued_low_disk", JANUARY, [], 0)
    if phase == "github":
        team.github.during.pop(f"{ISSUES}/1", None)
    elif phase == "staged-mail":
        monkeypatch.setattr(agent_mail_service, "send_message", send)
    for _ in range(6):
        host_watch.read(disk())
    found = await start()
    assert (found.rows[1].dispatch_status, found.briefs, found.launches) == ("dispatched", [1], 1)
    assert (await start()).briefs == [1]
