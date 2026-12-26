"""DP-D7a (#2694): an item is started when its assignment Mail is committed, whatever the launch does afterwards."""
import subprocess
from contextlib import nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from app.config import settings
from app.models.database import (
    AgentTeamLaunchItem, AgentTeamPreset, AgentTeamSlot, FactoryAuditEvent, GithubAttemptScopeRevision, GithubWorkItem,
    GithubWorkspace, MailMessage, TeamGithubScope,
)
from app.services import factory_audit_service, owner_observation_pause
from app.services.agent_bridge import spawn
from app.services.agent_mail_service import agent_mail_service
from app.services.agent_team_service import agent_team_service
from app.services import github_watcher_service as watcher
from app.services.github_app_auth_service import github_app_auth_service
from app.services.github_approval_service import github_approval_service
from app.services.github_dispatch_service import BriefNotStored, _item_identity, github_dispatch_service
from app.services.github_terminal_revision_service import TerminalRevisionContextChanged
from app.services.github_verification_service import github_verification_service
from app.services.github_watcher_service import defer_milestone_exit, github_watcher_service
from app.services.github_workspace_service import github_workspace_service
from tests import auth_clients
from tests.agent_teams.ready_round import dispatch_ready
from tests.agent_teams.test_agent_team_service import _provider, _ready_install_status
from tests.agent_teams.test_github_dispatch_service import (  # noqa: F401  (two autouse fixtures)
    _active_continuation, _pending_item, _team, _wal_dispatch_sessions, host_has_enough_memory, no_discovered_panes,
)
from tests.agent_teams.test_github_watcher_service import _FakeClient, _milestone_issue
from tests.agent_teams.test_repository_identity import store as store  # SQLite, or the opt-in PostgreSQL database

pytestmark = [pytest.mark.invariant, pytest.mark.asyncio]


READS = pytest.mark.parametrize("owner, name", [
    pytest.param(github_dispatch_service, "_assignment_stored", id="first-read"),
    pytest.param(watcher, "milestone_predecessor", id="brief-read"),
])


class ControllerStopped(BaseException):
    """The process ends here: no handler of the dispatch code may catch it."""


def _locked():
    return OperationalError("INSERT", {}, Exception("database is locked"))


async def _break_session(db, preset_id):
    """A failed write: without a rollback, the session refuses every later statement."""
    db.add(AgentTeamPreset(id=preset_id, name="duplicate", description="", created_by="t"))
    await db.flush()


@pytest_asyncio.fixture
async def factory(tmp_path, monkeypatch):
    """A team with one ready item in a database file, so that another session sees only what was committed."""
    wake = AsyncMock()
    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", wake)
    async with _wal_dispatch_sessions(tmp_path) as maker:
        async with maker() as db:
            _, _, scope = await _team(db)
            item = await _pending_item(db, scope, 2694)
            ids = SimpleNamespace(item=item.id, scope=scope.id, preset=scope.preset_id)
        launcher = AsyncMock(return_value=SimpleNamespace(launch_id=None, items=[
            SimpleNamespace(status="reused", tmux_target="deck:0.0", pane_pid=None)]))

        async def poll(launcher=launcher, gated=True):
            async with maker() as db:
                scope = await db.get(TeamGithubScope, ids.scope)
                slots = list((await db.scalars(select(AgentTeamSlot).order_by(AgentTeamSlot.position))).all())
                labels = dict.fromkeys((2694, 2697), ["area:backend"])
                if gated:
                    await dispatch_ready(db, scope, slots, launcher=launcher, labels=labels)
                else:
                    await github_dispatch_service.dispatch_pending(
                        db, scope, slots, launcher=launcher, issue_labels_by_number=labels)

        async def monitor():
            """One round of the monitor, in which the owner's session is gone."""
            async with maker() as db:
                scope = await db.get(TeamGithubScope, ids.scope)
                slots = list((await db.scalars(select(AgentTeamSlot).order_by(AgentTeamSlot.position))).all())
                await db.execute(update(GithubWorkItem).values(dispatched_at=datetime.utcnow() - timedelta(days=1)))
                await db.commit()
                await github_dispatch_service.monitor_dispatched(
                    db, scope, slots, dict.fromkeys((slot.id for slot in slots[1:]), "offline"))

        async def seen():
            async with maker() as db:
                item = await db.get(GithubWorkItem, ids.item)
                lease = await db.scalar(select(GithubWorkspace).where(GithubWorkspace.leased_item_id == item.id))
                mails = list((await db.scalars(select(MailMessage).where(
                    MailMessage.subject == "Autonomous dispatch: issue #2694").order_by(MailMessage.id))).all())
                return SimpleNamespace(item=item, lease=lease, mails=mails)

        yield SimpleNamespace(maker=maker, ids=ids, poll=poll, monitor=monitor, seen=seen, launcher=launcher, wake=wake)


def _fail_first(monkeypatch, owner, name, error):
    original, errors = getattr(owner, name), [error]

    async def call(*args, **kwargs):
        if errors:
            raise errors.pop()
        return await original(*args, **kwargs)

    monkeypatch.setattr(owner, name, call)


def _fail_store_commit(monkeypatch, *, committed):
    """Let the commit of the assignment fail, before it is written or after it."""
    original = agent_mail_service.send_message

    async def send(db, *args, **kwargs):
        message, commit = await original(db, *args, **kwargs), db.commit

        async def failing_commit():
            db.commit = commit
            if committed:
                await commit()
            raise _locked()

        db.commit = failing_commit
        return message

    monkeypatch.setattr(agent_mail_service, "send_message", send)


def _assert_started(state):
    assert state.item.first_brief_at is not None
    assert [mail.id for mail in state.mails] == [state.item.brief_message_id]
    assert state.lease is not None


def _assert_not_started(state):
    assert (state.item.first_brief_at, state.item.brief_message_id, state.mails) == (None, None, [])


async def test_mail_and_moment_are_one_commit(factory, monkeypatch):
    original = agent_mail_service.send_message

    async def stop_before_the_commit(db, *args, **kwargs):
        await original(db, *args, **kwargs)
        _assert_not_started(await factory.seen())  # nothing is visible while the transaction is open
        raise ControllerStopped

    with monkeypatch.context() as patch:
        patch.setattr(agent_mail_service, "send_message", stop_before_the_commit)
        with pytest.raises(ControllerStopped):
            await factory.poll()
    state = await factory.seen()
    _assert_not_started(state)
    assert state.item.unstarted_attempt == state.item.dispatch_attempt == 1


@pytest.mark.parametrize("owner, name, error", [
    pytest.param(agent_mail_service, "send_message", _locked(), id="database"),
    pytest.param(agent_mail_service, "send_message", RuntimeError("no Mail"), id="ordinary"),
    pytest.param(github_dispatch_service, "_assignment_stored", _locked(), id="first-read"),
    pytest.param(watcher, "milestone_predecessor", _locked(), id="brief-read"),
])
async def test_failed_mail_launches_nothing_and_frees_the_reservation(factory, monkeypatch, owner, name, error):
    _fail_first(monkeypatch, owner, name, error)
    await factory.poll()  # the launcher would report success for the reusable pane
    state = await factory.seen()
    _assert_not_started(state)
    assert (state.item.dispatch_status, state.item.pending_reason) == ("pending", "brief_not_stored")
    assert state.lease is None
    factory.launcher.assert_not_awaited()
    factory.wake.assert_not_awaited()

    assert (state.item.owner_slot_id, state.item.dispatch_nonce) == (None, None)  # DP-D7c gives the attempt back

    await factory.poll()
    state = await factory.seen()
    _assert_started(state)
    assert (state.item.dispatch_status, state.item.pending_reason) == ("dispatched", None)
    assert state.item.unstarted_attempt == state.item.dispatch_attempt == 2
    factory.launcher.assert_awaited_once()


@READS
async def test_unreadable_outcome_stays_uncertain(factory, monkeypatch, owner, name):
    _fail_first(monkeypatch, owner, name, _locked())
    _fail_first(monkeypatch, github_dispatch_service, "_assignment_stored", _locked())  # the reread
    with pytest.raises(OperationalError):
        await factory.poll()
    await factory.poll()
    state = await factory.seen()
    _assert_not_started(state)
    assert (state.item.dispatch_status, state.item.escalation_reason) == ("escalated", "launch_outcome_unknown")
    assert state.lease is not None
    factory.launcher.assert_not_awaited()


@READS
async def test_failed_read_keeps_an_assignment_that_was_stored_before(factory, monkeypatch, owner, name):
    await factory.poll()
    before = await factory.seen()
    async with factory.maker() as db:
        (await db.get(GithubWorkItem, factory.ids.item)).dispatch_status = "pending"
        await db.commit()
    _fail_first(monkeypatch, owner, name, _locked())
    if owner is watcher:  # without its brief this attempt cannot be launched again
        with pytest.raises(OperationalError):
            await factory.poll()
    else:
        await factory.poll(gated=False)  # with a gate the start does not read this first
    after = await factory.seen()
    _assert_started(after)
    assert after.item.first_brief_at == before.item.first_brief_at
    assert after.lease.lease_token == before.lease.lease_token
    assert after.item.dispatch_status == ("escalated" if owner is watcher else "dispatched")
    prompts = [call.kwargs.get("nudge_prompt", "") for call in factory.wake.await_args_list]
    assert sum("execute that assignment now" in prompt for prompt in prompts) == 1  # the other one is the escalation


@pytest.mark.parametrize("committed", [False, True])
async def test_error_of_the_commit_is_settled_by_the_row(factory, monkeypatch, committed):
    _fail_store_commit(monkeypatch, committed=committed)
    await factory.poll()
    state = await factory.seen()
    if committed:
        _assert_started(state)
    else:
        _assert_not_started(state)
        assert state.item.pending_reason == "brief_not_stored" and state.lease is None
    assert factory.launcher.await_count == int(committed)


@pytest.mark.parametrize("error", [_locked(), RuntimeError("no pane")], ids=["database", "ordinary"])
async def test_failed_wake_after_the_commit_still_launches(factory, error):
    factory.wake.side_effect = error
    await factory.poll()
    state = await factory.seen()
    _assert_started(state)
    assert state.item.dispatch_status == "dispatched"
    factory.launcher.assert_awaited_once()


async def test_same_attempt_never_gets_two_mails(factory):
    await factory.poll()
    before = await factory.seen()
    async with factory.maker() as db:
        item = await db.get(GithubWorkItem, factory.ids.item)
        slots = list((await db.scalars(select(AgentTeamSlot))).all())
        arguments = dict(preset_slots=slots, owner_slot_id=item.owner_slot_id, brief="The same attempt again.")
        await github_dispatch_service.store_assignment(db, item, identity=_item_identity(item), **arguments)
        factory.wake.assert_awaited_once()
        # A start that was ended or replaced in the meantime is refused, with and without a stored Mail.
        for field, value in (("dispatch_status", "cancelled"), ("dispatch_nonce", "another-start")):
            stale = _item_identity(item)
            setattr(item, field, value)
            await db.commit()
            with pytest.raises(BriefNotStored):
                await github_dispatch_service.store_assignment(db, item, identity=stale, **arguments)
    after = await factory.seen()
    _assert_started(after)
    assert after.item.first_brief_at == before.item.first_brief_at


async def test_stop_between_mail_and_launch_is_started(factory):
    factory.wake.side_effect = ControllerStopped
    with pytest.raises(ControllerStopped):
        await factory.poll()
    factory.wake.side_effect = None
    await factory.poll()
    state = await factory.seen()
    _assert_started(state)
    assert state.item.dispatch_status == "dispatched"
    factory.launcher.assert_not_awaited()


@pytest.mark.parametrize("broken_session", [False, True])
async def test_unknown_launch_is_started_and_not_sent_again(factory, broken_session):
    async def unknown(db, preset_id, _request):
        if broken_session:
            await _break_session(db, preset_id)
        raise RuntimeError("no answer")

    launcher = AsyncMock(side_effect=unknown)
    with pytest.raises(Exception):  # noqa: B017  (the poll reports either error)
        await factory.poll(launcher)
    await factory.poll(launcher)
    state = await factory.seen()
    _assert_started(state)
    assert (state.item.dispatch_status, state.item.escalation_reason) == ("escalated", "launch_outcome_unknown")
    launcher.assert_awaited_once()


async def _prepare_real_launch(factory, monkeypatch, tmp_path):
    """Let the real launch run with folders that exist, a ready provider and no session from before."""
    async with factory.maker() as db:
        for slot in (await db.scalars(select(AgentTeamSlot))).all():
            slot.repo_path = str(tmp_path)
        for workspace in (await db.scalars(select(GithubWorkspace))).all():
            workspace.path = str(tmp_path / f"ws-{workspace.id}")
            (tmp_path / f"ws-{workspace.id}").mkdir()
        await db.commit()
    launch_module = "app.services.agent_team_service"
    monkeypatch.setattr(f"{launch_module}.agent_mail_install_service.get_install_status",
                        AsyncMock(return_value=_ready_install_status()))
    monkeypatch.setattr(f"{launch_module}.get_provider", lambda _provider_id: _provider())
    monkeypatch.setattr(f"{launch_module}.discover_agent_sessions", lambda: [])


def _fake_tmux(monkeypatch, outcome, *, trust_changed=False):
    """The real spawn_session runs. Only its tmux call is replaced; it returns the names of the sessions it was given."""
    names = []

    def run(argv, **kwargs):
        assert argv[:4] == ["tmux", "new-session", "-d", "-s"]
        names.append(argv[4])
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if outcome == "missing":
            raise FileNotFoundError("tmux")
        return subprocess.CompletedProcess(argv, 1, "", "no space for a new pane")

    monkeypatch.setattr(spawn, "subprocess", SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired))
    monkeypatch.setattr(spawn, "prepare_workspace_trust", lambda *_args: trust_changed)
    monkeypatch.setattr(spawn, "get_provider", lambda _provider_id: SimpleNamespace(
        id="test", display_name="Test", build_spawn_command=lambda _options: ["true"],
        build_spawn_env=lambda _options: {}))
    return names


@pytest.mark.parametrize("notice, trust_changed", [("sent", False), ("sent", True), ("fails", False), ("stops", False)])
async def test_tmux_timeout_keeps_the_workspace_and_is_not_sent_again(
    factory, monkeypatch, tmp_path, notice, trust_changed,
):
    await _prepare_real_launch(factory, monkeypatch, tmp_path)
    names, leases, results = _fake_tmux(monkeypatch, "timeout", trust_changed=trust_changed), [], []

    async def launch(*args):
        leases.append((await factory.seen()).lease)
        results.append(await agent_team_service.launch(*args))
        return results[-1]

    async def broken_notice(db, *_args, **_kwargs):
        if notice == "fails":
            raise _locked()
        await db.commit()  # the factory stops when the notice is stored
        raise ControllerStopped

    if notice != "sent":
        monkeypatch.setattr(github_dispatch_service, "_send_escalation_broadcast", broken_notice)
    with pytest.raises(ControllerStopped) if notice == "stops" else nullcontext():
        await factory.poll(launch)
    await factory.poll(launch)
    state = await factory.seen()
    _assert_started(state)
    assert len(names) == 1
    assert (state.lease.id, state.lease.lease_token) == (leases[0].id, leases[0].lease_token)
    assert (state.item.dispatch_status, state.item.escalation_reason) == ("escalated", "launch_outcome_unknown")
    assert names[0] in state.item.status_note
    async with factory.maker() as db:
        entry = (await db.scalars(select(AgentTeamLaunchItem))).one()
        assert (entry.launch_id, entry.status, entry.block_code) == (
            state.item.launch_id, "failed", "launch_outcome_unknown")
        assert (entry.session_name, entry.tmux_target) == (names[0], None)
        # The launch dialog shows the name and the message of the result, not its error.
        assert results[0].items[0].message == entry.message == ("Workspace trust prepared. " if trust_changed else "") + (
            f"tmux new-session timed out. The session {names[0]} can be running. Check it before you launch again.")
        # The lease has no process on record. So no later step gives it back by itself, also not after the time limit.
        lease = await db.get(GithubWorkspace, state.lease.id)
        lease.leased_at -= timedelta(days=30)
        await db.commit()
        assert await github_workspace_service.reclaim_stale(db, await db.get(TeamGithubScope, factory.ids.scope)) == 0


@pytest.mark.parametrize("tmux", [True, False], ids=["timeout", "launcher-raised"])
@pytest.mark.parametrize("nudge_error", [None, _locked(), RuntimeError("no pane")], ids=["sent", "database", "ordinary"])
async def test_decision_after_the_escalation_wins_also_when_its_nudge_fails(
    factory, monkeypatch, tmp_path, nudge_error, tmux,
):
    """The notice is stored before the nudge. So another writer can end the item while the nudge runs."""
    await _prepare_real_launch(factory, monkeypatch, tmp_path)
    _fake_tmux(monkeypatch, "timeout")
    columns = [column.key for column in GithubWorkItem.__table__.columns]
    decided = []

    async def nudge(*_args, **_kwargs):
        if factory.wake.await_count == 1:
            return  # the assignment
        async with factory.maker() as db:
            item = await db.get(GithubWorkItem, factory.ids.item)
            assert (item.dispatch_status, item.escalation_reason) == ("escalated", "launch_outcome_unknown")
            assert (item.launch_id is not None) is tmux
            await github_workspace_service.release(db, item.id)
            await defer_milestone_exit(db, await db.get(TeamGithubScope, factory.ids.scope), item, "V2")
            await db.refresh(item)
            decided.append({name: getattr(item, name) for name in columns})
        if nudge_error is not None:
            raise nudge_error

    factory.wake.side_effect = nudge
    with nullcontext() if tmux else pytest.raises(RuntimeError, match="no answer"):
        await factory.poll(agent_team_service.launch if tmux else AsyncMock(side_effect=RuntimeError("no answer")))
    state = await factory.seen()
    assert len(decided) == 1 and decided[0]["dispatch_status"] == "cancelled"
    assert {name: getattr(state.item, name) for name in columns} == decided[0]
    assert state.lease is None


@pytest.mark.parametrize("nudge_error", [None, _locked(), RuntimeError("no pane")], ids=["sent", "database", "ordinary"])
@pytest.mark.parametrize("decision", ["cancelled", "deferred", "new attempt", "another reason"])
async def test_decision_after_a_monitor_escalation_wins_also_when_its_nudge_fails(factory, decision, nudge_error):
    """The monitors use the general ``escalate``. The item is free for others as soon as the notice is stored."""
    await factory.poll()
    columns = [column.key for column in GithubWorkItem.__table__.columns]
    decided = []

    async def nudge(*_args, **_kwargs):
        async with factory.maker() as db:
            item = await db.get(GithubWorkItem, factory.ids.item)
            assert (item.dispatch_status, item.escalation_reason) == ("escalated", "owner_offline")
            if decision == "cancelled":
                item.dispatch_status, item.status_note = "cancelled", "Ended by the operator."
            elif decision == "deferred":
                await github_workspace_service.release(db, item.id)
                await defer_milestone_exit(db, await db.get(TeamGithubScope, factory.ids.scope), item, "V2")
            elif decision == "new attempt":
                item.dispatch_status, item.escalation_reason, item.dispatch_nonce = "dispatched", None, "next-attempt"
            else:
                item.escalation_reason, item.status_note = "abandoned_by_operator", "Ended by the operator."
            await db.commit()
            await db.refresh(item)
            decided.append({name: getattr(item, name) for name in columns})
        if nudge_error is not None:
            raise nudge_error

    factory.wake.side_effect = nudge
    await factory.monitor()
    state = await factory.seen()
    assert len(decided) == 1
    assert {name: getattr(state.item, name) for name in columns} == decided[0]


@pytest.mark.parametrize("stored", [False, True], ids=["before-it-is-stored", "in-its-nudge"])
async def test_failed_notice_keeps_what_the_caller_saved_with_the_escalation(factory, monkeypatch, stored):
    await factory.poll()

    async def fail(db, *_args, **_kwargs):
        await _break_session(db, factory.ids.preset)

    failing = AsyncMock(side_effect=fail)
    monkeypatch.setattr(*((agent_mail_service, "auto_nudge_members") if stored else
                          (github_dispatch_service, "_send_escalation_broadcast")), failing)
    async with factory.maker() as db:
        item, scope = await db.get(GithubWorkItem, factory.ids.item), await db.get(TeamGithubScope, factory.ids.scope)
        scope.max_verification_retries = 0
        await db.commit()
        await github_verification_service._record_failed_verification_attempt(
            db, scope, item, "a" * 40, "Checks failed.", subject="Checks", body_markdown="Checks failed.", payload={},
            retry_status="dispatched", owner_notice_sent=True)
    item = (await factory.seen()).item
    assert failing.await_count == 1
    assert (item.dispatch_status, item.escalation_reason) == ("escalated", "retry_count_exhausted")
    assert (item.retry_count, item.last_verified_sha) == (1, "a" * 40)


DECISIONS = pytest.mark.parametrize("decision", ["cancelled", "deferred", "new attempt"])


class Attempts:
    """#3136: running attempts, and a second session that decides about one of them at a chosen moment."""

    def __init__(self, store, wake):
        self.store, self.wake, self.after_decision = store, wake, None

    async def start(self, count=1, *, revision="completed", **values):
        async with self.store() as db:
            _, _, scope = await _team(db)
            old, self.ids = datetime.utcnow() - timedelta(days=1), []
            for number in range(1, count + 1):  # The number of an owner's slot must differ from its member's.
                owner = AgentTeamSlot(id=100 + number, preset_id=scope.preset_id, position=1 + number, display_name=f"Owner {number}",
                                      provider="codex-cli", repo_id="r", repo_path="/tmp/r", repo_name="r")
                db.add(owner)
                await db.flush()
                item, _, row, _ = await _active_continuation(
                    db, scope, owner, issue_number=number, activated_at=old, owner_contact_at=old)
                item.continuation_nudged_at = old + timedelta(minutes=1)
                row.status = revision
                for name, value in values.items():
                    setattr(item, name, value)
                self.ids.append(item.id)
            await db.commit()
            self.head_ref = item.dispatch_head_ref
            self.scope, self.repo = scope.id, {"full_name": f"{scope.repo_owner}/{scope.repo_name}"}

    async def rows(self):
        async with self.store() as db:
            return [(await db.execute(select(model.__table__).order_by(model.id))).all() for model in (
                GithubWorkItem, GithubAttemptScopeRevision, GithubWorkspace, MailMessage, FactoryAuditEvent)]

    async def decide(self, decision):
        if self.after_decision is not None:
            return
        async with self.store() as db:
            item, scope = await db.get(GithubWorkItem, self.ids[-1]), await db.get(TeamGithubScope, self.scope)
            status = item.dispatch_status
            if decision == "cancelled":
                item.dispatch_status, item.status_note = "cancelled", "Ended by the operator."
                item.escalation_reason = None
            elif decision in ("merged", "verifying"):
                item.dispatch_status, item.escalation_reason, item.status_note = decision, None, None
            elif decision == "closed pull request":  # An owner's report. The item stays escalated in the same attempt.
                item.escalation_reason, item.status_note = "pr_closed_unmerged", "PR #1 was closed without being merged."
            elif decision == "stopped":
                await github_dispatch_service.abandon_by_operator(
                    db, item, "Stopped by the operator.", actor=factory_audit_service.derive_actor(actor_kind="operator"))
            elif decision == "retry asked":  # The owner still holds the workspace, so the item stays escalated.
                await github_dispatch_service.reset_for_retry(db, item)
            else:
                item.dispatch_status = "escalated"
                await github_workspace_service.release(db, item.id)
                await db.commit()
                if decision == "deferred":
                    await defer_milestone_exit(db, scope, item, "V2")
                else:
                    pr_number = item.pr_number
                    await github_dispatch_service.reset_for_retry(db, item)
                    item.dispatch_status = "dispatched" if status == "escalated" else status
                    item.dispatch_nonce, item.pr_number = "next-attempt", pr_number
                    item.dispatched_at = datetime.utcnow()
            await db.commit()
        self.after_decision = await self.rows()

    async def monitor(self, name):
        async with self.store() as db:
            scope = await db.get(TeamGithubScope, self.scope)
            slots = list((await db.scalars(select(AgentTeamSlot).order_by(AgentTeamSlot.position))).all())
            wakes = [dict.fromkeys((slot.id for slot in slots[1:]), "offline")] if name == "monitor_dispatched" else []
            await getattr(github_dispatch_service, name)(db, scope, slots, *wakes)

    async def verify(self, answer, decision):
        """One round of the verifier. The decision is made while GitHub answers about the pull request."""
        async def get_pull(*_args, **_kwargs):
            await self.decide(decision)
            head = "someone/else" if answer == "wrong head" else self.head_ref
            return {"number": 1, "state": "closed", "merged_at": None, "base": {"ref": "master", "repo": self.repo},
                    "head": {"ref": head, "sha": "a" * 40, "repo": self.repo}}

        async with self.store() as db:
            await github_verification_service.process_scope(
                db, await db.get(TeamGithubScope, self.scope), SimpleNamespace(get_pull=get_pull))

    async def report(self, report, answer, decision=None):
        """The owner reports a pull request. The decision is made while GitHub answers about it."""
        def pull(number):
            merged = {"merged": True, "merged_at": "2026-12-26T00:00:00Z", "merge_commit_sha": "b" * 40}
            return {"number": number, "state": "open" if "open" in answer else "closed", "merged": False, "merged_at": None,
                    "draft": True, "user": {"login": "deck[bot]"}, "base": {"ref": "master", "repo": self.repo},
                    "head": {"ref": self.head_ref, "sha": "a" * 40, "repo": self.repo}, **(merged if answer == "merged" else {})}

        async def pulls(*_args, **_kwargs):
            if decision is not None:
                await self.decide(decision)
            return [pull(7), pull(8)] if answer == "two open" else [pull(7)]

        async def get_pull(*_args, **_kwargs):
            return (await pulls())[0]

        client = SimpleNamespace(
            get_pull=get_pull, list_pulls_for_head=pulls, get_repository=AsyncMock(return_value={"default_branch": "master"}),
            get_ref=AsyncMock(return_value={"ref": f"refs/heads/{self.head_ref}"}))
        async with self.store() as db:
            item, scope = await db.get(GithubWorkItem, self.ids[0]), await db.get(TeamGithubScope, self.scope)
            if report == "pr_opened":
                return await github_verification_service.report_pr_opened(db, item, scope, 7, client)
            scope.github_auth_mode, scope.github_app_installation_id = "app", 5
            workspace = (await db.scalars(select(GithubWorkspace).where(GithubWorkspace.leased_item_id == item.id))).one()
            await db.commit()
            await github_verification_service.report_pr_ready(db, item, scope, self.head_ref, workspace.lease_token, client)


@pytest_asyncio.fixture
async def attempts(store, monkeypatch):
    wake = AsyncMock()
    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", wake)
    return Attempts(store, wake)


@DECISIONS
@pytest.mark.parametrize("nudge_error", [None, _locked()], ids=["sent", "failed"])
@pytest.mark.parametrize("monitor", ["monitor_dispatched", "monitor_continuation"])
async def test_monitor_keeps_a_decision_made_during_the_notice_of_another_item(attempts, monitor, nudge_error, decision):
    """The failed notice reloads the second item. Then the item is current again, but no longer in this round."""
    if monitor == "monitor_dispatched":
        await attempts.start(2, active_scope_revision=0, pr_number=None)
    else:
        await attempts.start(2, revision="active")

    async def nudge(*_args, **_kwargs):
        await attempts.decide(decision)
        if nudge_error is not None:
            raise nudge_error

    attempts.wake.side_effect = nudge
    await attempts.monitor(monitor)
    assert attempts.after_decision is not None
    assert await attempts.rows() == attempts.after_decision


@DECISIONS
async def test_refused_escalation_saves_nothing_of_its_caller(attempts, monkeypatch, caplog, decision):
    """The decision comes after the monitor has read the item, right before it ends the revision and escalates."""
    await attempts.start(revision="active")

    async def gap(*_args):
        await attempts.decide(decision)
        return False

    monkeypatch.setattr(owner_observation_pause, "handle_observation_gap", gap)
    caplog.set_level("INFO", logger="app.services.github_dispatch_service")
    await attempts.monitor("monitor_continuation")
    assert await attempts.rows() == attempts.after_decision
    refusals = [record for record in caplog.records if "changed after it was read" in record.message]
    assert [record.levelname for record in refusals] == ["INFO"]


@DECISIONS
@pytest.mark.parametrize("status", ["verifying", "ready_for_review"])
@pytest.mark.parametrize("answer, retries", [("wrong head", 0), ("wrong head", 9), ("closed", 0)])
async def test_verifier_keeps_a_decision_made_while_github_answers(attempts, answer, retries, status, decision):
    await attempts.start(active_scope_revision=0, dispatch_status=status, ack_received_at=datetime.utcnow())
    async with attempts.store() as db:
        (await db.get(TeamGithubScope, attempts.scope)).max_verification_retries = retries
        await db.commit()
    await attempts.verify(answer, decision)
    assert await attempts.rows() == attempts.after_decision


@DECISIONS
@pytest.mark.parametrize("answer, heads", [("wrong head", 1), ("wrong head", 9), ("closed", 9)])
async def test_verifier_keeps_a_decision_about_a_submitted_revision(attempts, answer, heads, decision):
    await attempts.start(revision="submitted", dispatch_status="verifying", ack_received_at=datetime.utcnow())
    async with attempts.store() as db:
        row = (await db.scalars(select(GithubAttemptScopeRevision))).one()
        row.max_failed_heads, row.submitted_at, row.submitted_head_sha = heads, datetime.utcnow(), "a" * 40
        await db.commit()
    await attempts.verify(answer, decision)
    assert await attempts.rows() == attempts.after_decision


@DECISIONS
@pytest.mark.parametrize("retries", [0, 9])
async def test_decision_after_a_failed_verification_wins(attempts, retries, decision):
    """The charge, the owner's Mail and the new state are one commit. Only then is the owner woken."""
    await attempts.start(active_scope_revision=0, dispatch_status="verifying", ack_received_at=datetime.utcnow())
    seen = []

    async def nudge(*_args, **_kwargs):
        if not seen:
            item, = (await attempts.rows())[0]
            seen.append((item.dispatch_status, item.retry_count, item.last_verified_sha))
            await attempts.decide(decision)

    attempts.wake.side_effect = nudge
    async with attempts.store() as db:
        item, scope = await db.get(GithubWorkItem, attempts.ids[0]), await db.get(TeamGithubScope, attempts.scope)
        scope.max_verification_retries = retries
        await db.commit()
        await github_verification_service._record_failed_verification_attempt(
            db, scope, item, "a" * 40, "Checks failed.", subject="Checks", body_markdown="Checks failed.", payload={},
            retry_status="dispatched")
    assert seen == [("dispatched" if retries else "escalated", 1, "a" * 40)]
    after = await attempts.rows()
    assert after == attempts.after_decision
    notices = ["Checks"] if retries else ["Checks", "Autonomy escalation: retry_count_exhausted"]
    assert [mail.subject for mail in after[3]][:len(notices)] == notices


@pytest.fixture
def github_app(monkeypatch):
    monkeypatch.setattr(settings, "github_app_bot_login", "deck[bot]")
    monkeypatch.setattr(github_app_auth_service, "require_configuration", lambda **_kwargs: None)
    monkeypatch.setattr(github_app_auth_service, "mint_repository_token", AsyncMock(return_value="fake"))


REPORTED = {"active_scope_revision": 0, "pr_number": None, "dispatch_base_ref": "origin/master"}


@DECISIONS
@pytest.mark.parametrize("report, answer, issue_type", [
    ("pr_opened", "open", "code"), ("pr_opened", "open", "design"), ("pr_opened", "merged", "code"),
    ("pr_opened", "closed", "code"), ("pr_ready", "open", "code"), ("pr_ready", "open", "design"),
    ("pr_ready", "two open", "code"), ("pr_ready", "merged", "code"), ("pr_ready", "closed", "code"),
])
async def test_report_keeps_a_decision_made_while_github_answers(
    attempts, github_app, report, answer, issue_type, decision,
):
    """#3147: the report of an attempt that is no longer current is refused, and nothing of it is saved."""
    await attempts.start(**REPORTED, issue_type=issue_type)
    with pytest.raises(TerminalRevisionContextChanged):
        await attempts.report(report, answer, decision)
    assert await attempts.rows() == attempts.after_decision


@pytest.mark.parametrize("asked_before", [False, True], ids=["first", "again"])
@pytest.mark.parametrize("decision", ["stopped", "retry asked"])
@pytest.mark.parametrize("answer", ["open", "merged", "closed"])
async def test_report_keeps_a_decision_about_an_escalated_item(attempts, github_app, answer, decision, asked_before):
    """The item stays escalated in the same attempt. Only the reason or the time of the retry request differs."""
    asked = datetime.utcnow() - timedelta(hours=1) if asked_before else None
    await attempts.start(**REPORTED, dispatch_status="escalated", escalation_reason="plan_blocked", retry_requested_at=asked)
    with pytest.raises(TerminalRevisionContextChanged):
        await attempts.report("pr_opened", answer, decision)
    assert await attempts.rows() == attempts.after_decision


@DECISIONS
async def test_decision_after_the_design_review_notice_wins(attempts, github_app, decision):
    """The new state and its Mail are one commit. Nothing is written after the members are woken."""
    await attempts.start(**REPORTED, issue_type="design")
    seen = []

    async def nudge(*_args, **_kwargs):
        if not seen:
            item, = (await attempts.rows())[0]
            seen.append((item.dispatch_status, item.pr_number))
            await attempts.decide(decision)

    attempts.wake.side_effect = nudge
    await attempts.report("pr_opened", "open")
    assert seen == [("awaiting_human_review", 7)]
    assert await attempts.rows() == attempts.after_decision


@pytest.mark.parametrize("decision", ["merged", "cancelled", "deferred", "new attempt", "verifying"])
async def test_abandon_keeps_a_decision_made_after_the_route_read_the_item(attempts, monkeypatch, decision):
    """#3166: the Director gets the present state. No escalation, audit fact or broadcast is saved."""
    await attempts.start(active_scope_revision=0)
    abandon = github_dispatch_service.abandon_by_operator

    async def late(*args, **kwargs):
        await attempts.decide(decision)
        return await abandon(*args, **kwargs)

    monkeypatch.setattr(github_dispatch_service, "abandon_by_operator", late)
    with auth_clients.gated_app(attempts.store) as app:
        async with attempts.store() as db:
            preset_id = (await db.get(TeamGithubScope, attempts.scope)).preset_id
            async with auth_clients.director(app, db, preset_id) as director:
                response = await director.post(
                    f"/api/v1/agent-teams/github-work-items/{attempts.ids[0]}/abandon", json={"reason": "Stop."})
    present = attempts.after_decision[0][0].dispatch_status
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert (detail["block_code"], detail["dispatch_status"]) == ("work_item_context_changed", present)
    assert f"`{present}`" in detail["message"]
    assert await attempts.rows() == attempts.after_decision
    attempts.wake.assert_not_awaited()


@pytest.mark.parametrize("decision", ["merged", "cancelled", "deferred", "new attempt", "verifying", "closed pull request"])
@pytest.mark.parametrize("moment", ["own reads", "notice of another item", "failed notice of another item"])
async def test_budget_stop_keeps_a_decision_made_after_the_monitor_read_the_item(
    attempts, monkeypatch, caplog, moment, decision,
):
    own = moment == "own reads"
    await attempts.start(1 if own else 2, dispatch_status="escalated", escalation_reason="plan_blocked",
                         ack_received_at=datetime.utcnow())
    async with attempts.store() as db:
        scope = await db.get(TeamGithubScope, attempts.scope)
        scope.continuation_enabled, scope.max_continuation_failed_heads = True, 0
        (await db.get(AgentTeamPreset, scope.preset_id)).autonomy_enabled = True
        await db.commit()
    usage = github_approval_service.continuation_budget_usage

    async def late_usage(*args):
        result = await usage(*args)
        await attempts.decide(decision)
        return result

    async def nudge(*_args, **_kwargs):
        await attempts.decide(decision)
        if moment.startswith("failed"):
            raise RuntimeError("The pane is gone.")

    if own:
        monkeypatch.setattr(github_approval_service, "continuation_budget_usage", late_usage)
    else:
        attempts.wake.side_effect = nudge
    caplog.set_level("INFO", logger="app.services.github_dispatch_service")
    await attempts.monitor("monitor_recovery")
    after = await attempts.rows()
    assert after == attempts.after_decision
    if not own:  # The unchanged item before it is stopped, with its notice, as before.
        assert after[0][0].escalation_reason == "continuation_budget_exhausted"
        assert [mail.subject for mail in after[3]] == ["Autonomy escalation: continuation_budget_exhausted"]
    refusals = [record.levelname for record in caplog.records if "changed after it was read" in record.message]
    # An item without its workspace is skipped before the budget is read.
    assert refusals == ([] if not own and decision in ("deferred", "new attempt") else ["INFO"])


@pytest.mark.parametrize("outcome, trust_changed", [("refused", True), ("missing", False)])
async def test_definite_tmux_error_releases_the_workspace(factory, monkeypatch, tmp_path, outcome, trust_changed):
    await _prepare_real_launch(factory, monkeypatch, tmp_path)
    names = _fake_tmux(monkeypatch, outcome, trust_changed=trust_changed)
    await factory.poll(agent_team_service.launch)
    state = await factory.seen()
    assert len(names) == 1
    assert (state.item.dispatch_status, state.item.escalation_reason) == ("failed", None)
    assert state.item.launch_id is not None
    assert state.lease is None
    async with factory.maker() as db:
        entry = (await db.scalars(select(AgentTeamLaunchItem))).one()
        assert (entry.status, entry.block_code, entry.session_name) == ("failed", None, None)
        assert entry.message == ("Workspace trust prepared. Session spawn failed." if trust_changed else None)


async def test_cancellation_wins_over_a_late_tmux_timeout(factory, monkeypatch, tmp_path):
    await _prepare_real_launch(factory, monkeypatch, tmp_path)
    names = _fake_tmux(monkeypatch, "timeout")

    async def launch(*args):
        result = await agent_team_service.launch(*args)
        async with factory.maker() as db:
            item = await db.get(GithubWorkItem, factory.ids.item)
            item.dispatch_status, item.status_note = "cancelled", "Ended by the operator."
            await db.commit()
        return result

    await factory.poll(launch)
    state = await factory.seen()
    assert len(names) == 1
    assert (state.item.dispatch_status, state.item.escalation_reason) == ("cancelled", None)
    assert state.item.status_note == "Ended by the operator."
    assert state.lease is not None


@pytest.mark.parametrize("broken_session", [False, True])
async def test_binding_failure_after_the_spawn_keeps_the_lease(factory, monkeypatch, tmp_path, broken_session):
    await _prepare_real_launch(factory, monkeypatch, tmp_path)
    spawned = {"session_name": "ws-abcd", "tmux_target": "ws-abcd:0.0", "pane_pid": 4242}
    monkeypatch.setattr("app.services.agent_team_service.spawn_session", lambda *_args, **_kwargs: spawned)

    async def no_binding(db, **_kwargs):
        if broken_session:
            await _break_session(db, factory.ids.preset)
        raise RuntimeError("no binding")

    monkeypatch.setattr(agent_team_service, "_write_pane_binding", no_binding)
    results = []

    async def launch(*args):
        results.append(await agent_team_service.launch(*args))
        return results[-1]

    await factory.poll(launch)
    state = await factory.seen()
    _assert_started(state)
    assert state.item.dispatch_status == "failed"
    result = results[0].items[0]
    assert result.status == "failed" and result.error
    assert (result.session_name, result.tmux_target, result.pane_pid) == ("ws-abcd", "ws-abcd:0.0", 4242)
    async with factory.maker() as db:
        assert await db.scalar(select(AgentTeamLaunchItem.tmux_target)) == "ws-abcd:0.0"


async def test_retry_keeps_started(factory):
    await factory.poll()
    first = await factory.seen()
    async with factory.maker() as db:
        await github_workspace_service.release(db, factory.ids.item)
        item = await db.get(GithubWorkItem, factory.ids.item)
        item.first_brief_at -= timedelta(hours=1)
        started_at = item.first_brief_at
        await db.commit()
        await github_dispatch_service.reset_for_retry(db, item)
        await db.commit()
    assert (await factory.seen()).item.first_brief_at == started_at
    await factory.poll()
    second = await factory.seen()
    assert second.item.first_brief_at == started_at
    assert [mail.id for mail in second.mails] == [first.item.brief_message_id, second.item.brief_message_id]
    assert second.item.unstarted_attempt == second.item.dispatch_attempt == 2


async def test_new_item_after_a_milestone_return_is_not_started(factory):
    await factory.poll()
    async with factory.maker() as db:
        await github_workspace_service.release(db, factory.ids.item)
        scope = await db.get(TeamGithubScope, factory.ids.scope)
        preset = await db.get(AgentTeamPreset, factory.ids.preset)
        preset.backlog_milestone = "V1"
        item = await db.get(GithubWorkItem, factory.ids.item)
        item.dispatch_status, item.escalation_reason = "escalated", "owner_offline"
        await db.commit()
        await defer_milestone_exit(db, scope, item, "V2")
        returned_at = datetime.utcnow() + timedelta(minutes=1)
        home = {**_milestone_issue(scope, "V1", returned_at.strftime("%Y-%m-%dT%H:%M:%SZ")), "number": 2694}
        await github_watcher_service.poll_scope(db, scope, _FakeClient(labeled=[home], by_number={2694: home}))
        items = list((await db.scalars(select(GithubWorkItem).order_by(GithubWorkItem.id))).all())
        assert [entry.dispatch_status for entry in items] == ["cancelled", "pending"]
        assert items[0].first_brief_at is not None
        assert (items[1].first_brief_at, items[1].unstarted_attempt) == (None, None)
