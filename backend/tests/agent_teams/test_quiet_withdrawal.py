"""DP-D8 (#2697): an item that has not started ends quietly when its issue was closed or lost the ready label.

Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, FactoryAuditEvent, GithubWorkItem, MailMessage, OperationsFinding, TeamGithubScope,
)
from app.services import campaign_record_service, github_coordination_service, github_dispatch_service as dispatch
from app.services import github_withdrawal_service as withdrawal
from app.services.github_watcher_service import github_watcher_service
from app.services.retro_attempt_collector import collect_team_attempts
from tests.agent_teams.ready_round import claim_start, dispatch_ready
from tests.agent_teams.test_delivery_records import JANUARY
from tests.agent_teams.test_dependency_hold import factory, is_released  # noqa: F401 - the fixture
from tests.agent_teams.test_repository_identity import store  # noqa: F401 - the fixture
from tests.auth_clients import director, gated_app

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

READY = ("albiex-synth-city-ready",)
V2 = {"number": 2, "title": "V2"}


@pytest_asyncio.fixture
async def team(factory):  # noqa: F811
    """The rows of ``factory``, GitHub's answer for an issue that is not in the list, and a round of withdrawal."""
    def answer(number=1, *, labels=(), **changes):
        factory.github.answers[f"/repos/Acme/App/issues/{number}"] = {
            **factory.github.issue(number, labels=labels), **changes}

    async def scope_of(db, item_id):
        scope = await db.scalar(select(TeamGithubScope).join(GithubWorkItem).where(GithubWorkItem.id == item_id))
        await db.commit()
        return scope

    async def withdraw(item_id, ready=None):
        ready = ready or (await factory.reading(item_id))[0]
        async with factory.store() as db:
            await withdrawal.withdraw_absent(db, await scope_of(db, item_id), ready)
            assert not db.in_transaction()
        return await factory.seen(item_id)

    async def poll(item_id):
        async with factory.store() as db:
            await github_watcher_service.poll_scope(db, await scope_of(db, item_id), factory.github.client)

    async def rows(model, *where):
        async with factory.store() as db:
            return (await db.scalars(select(model).where(*where).order_by(model.id))).all()

    async def withdrawn():
        return await rows(FactoryAuditEvent, FactoryAuditEvent.event_kind == "work_item_withdrawn")

    async def staffed():
        """Give the team a Leader, so that it may dispatch."""
        async with factory.store.begin() as db:
            preset = await db.scalar(select(AgentTeamPreset))
            leader = AgentTeamSlot(preset_id=preset.id, position=0, display_name="Leader", provider="codex-cli",
                                   repo_id="app", repo_path="/fixture", repo_name="app")
            db.add(leader)
            await db.flush()
            preset.leader_slot_id = leader.id

    return SimpleNamespace(**{**vars(factory), **dict(
        answer=answer, withdraw=withdraw, poll=poll, evaluate=factory.poll, rows=rows, withdrawn=withdrawn,
        scope_of=scope_of, staffed=staffed)})


def is_withdrawn(row):
    return row.dispatch_status == "cancelled" and row.milestone_replaced_at is not None and is_released(row)


async def test_label_removed_withdraws_without_an_alarm(team):
    item = await team.add(pending_reason="queued_slot_busy")
    team.answer(milestone=V2)  # this team has no milestone, so that of the issue does not matter

    row = await team.withdraw(item)

    assert is_withdrawn(row) and (row.pending_reason, row.escalation_reason) == (None, None)
    event, = await team.withdrawn()
    assert (event.item_id, event.sanitized_reason, event.action_outcome) == (item, "label_removed", "applied")
    assert event.fact_time <= event.occurred_at == row.milestone_replaced_at
    assert await team.rows(MailMessage) == await team.rows(OperationsFinding) == []


async def test_label_of_another_case_withdraws_nothing(team):
    item = await team.add()
    team.answer(labels=(READY[0].upper(),))
    before = await team.seen(item)

    assert await team.withdraw(item) == before and await team.withdrawn() == []


async def test_closed_issue_is_withdrawn(team):
    """The label of a closed issue does not matter, and its milestone neither."""
    item = await team.add()
    await team.change(item, AgentTeamPreset, backlog_milestone="V1")
    team.answer(state="closed", labels=READY)

    assert is_withdrawn(await team.withdraw(item))
    assert [event.sanitized_reason for event in await team.withdrawn()] == ["issue_closed"]


async def test_label_added_again_makes_a_new_item(team):
    old = await team.add()
    team.answer(labels=READY)  # it got the label after the list was read
    assert (await team.withdraw(old)).dispatch_status == "pending"
    team.answer()
    await team.withdraw(old)
    await team.poll(old)
    assert len(await team.rows(GithubWorkItem)) == 1

    team.github.listed = {1: []}
    await team.poll(old)

    first, second = await team.rows(GithubWorkItem)
    assert (first.id, first.dispatch_status) == (old, "cancelled")
    assert (second.issue_number, second.dispatch_status, second.milestone_replaced_at) == (1, "pending", None)


@pytest.mark.parametrize("held", [False, True])
async def test_late_removal_does_not_replace_a_faster_reading(team, held):
    """#2703: both polls saw the same second. A held item does not look changed, but its check has a time."""
    item = await team.add()
    if held:
        team.github.listed = {1: [team.blocker(40)]}
        await team.poll(item)
        await team.evaluate(item)
        team.github.listed = {}
    team.answer()
    late, _links = await team.reading(item)
    team.answer(updated_at="2099-01-01T00:00:00Z")
    newer, _links = await team.reading(item)
    team.github.listed = {1: [team.blocker(40)] if held else []}  # the label came back in the same second
    await team.poll(item)
    if held:
        await team.evaluate(item)
    assert (await team.withdraw(item, late)).dispatch_status == "pending"
    assert is_withdrawn(await team.withdraw(item, newer))


@pytest.mark.parametrize("state", ["held", "marked", "paused", "prepared"])
async def test_withdrawal_whatever_the_state(team, state):
    item = await (team.reserve() if state == "prepared" else team.add())
    if state == "held":
        team.github.listed = {1: [team.blocker(40)]}
        assert (await team.evaluate(item)).dependency_hold
        team.github.listed = {}
    elif state == "marked":
        await team.change(item, attention_disposition={
            "kind": "waiting", "dependency_issue_number": 40, "audit_event_id": 7})
    elif state == "paused":
        await team.change(item, AgentTeamPreset, dispatch_paused=True)
    team.answer()

    assert is_withdrawn(await team.withdraw(item))
    assert team.credentials.attempts == (state == "prepared")


async def test_repository_and_branch_can_change_after_withdrawal(team):
    item = await team.reserve()
    team.answer()
    with gated_app(team.store) as app:
        async with team.store() as db:
            scope = await team.scope_of(db, item)
            if db.get_bind().dialect.name != "sqlite":
                pytest.skip("The route changes a scope only on SQLite")
            async with director(app, db, scope.preset_id) as person:
                async def change():
                    answer = await person.patch(f"/api/v1/agent-teams/github-scopes/{scope.id}", json={
                        "repo_name": "Other", "base_ref": "origin/next"})
                    return answer.status_code, answer.json().get("detail")

                assert await change() == (409, "scope_identity_in_use")
                await team.withdraw(item)
                assert await change() == (200, None)


async def test_started_item_still_escalates(team, monkeypatch):
    item = await team.reserve(first_brief_at=JANUARY)
    await team.staffed()
    team.answer()

    before = await team.seen(item)
    with monkeypatch.context() as patch:
        patch.setattr(withdrawal, "release_unstarted", None)  # it is not even tried
        assert await team.withdraw(item) == before

    async with team.store() as db:
        scope = await team.scope_of(db, item)
        slots = list((await db.scalars(select(AgentTeamSlot))).all())
        await dispatch_ready(db, scope, slots, details={1: {"labels": []}})
    row = await team.seen(item)
    assert (row.dispatch_status, row.escalation_reason, row.lease) == ("escalated", "dispatch_label_removed", "lease")


@pytest.mark.parametrize("answer", [httpx.Response(500), {"number": 1, "state": "closed"}], ids=["failed", "malformed"])
async def test_unreadable_issue_withdraws_nothing(team, answer):
    item, other = await team.reserve(), None
    async with team.store.begin() as db:  # a second issue of the same team: it is read, so it is withdrawn
        scope = await db.scalar(select(TeamGithubScope))
        other = GithubWorkItem(scope_id=scope.id, issue_number=2, issue_title="Fixture", issue_type="code",
                               issue_url="https://example.invalid/i", github_updated_at=JANUARY)
        db.add(other)
    team.github.answers["/repos/Acme/App/issues/1"] = answer
    team.answer(2)
    before = await team.seen(item)

    assert await team.withdraw(item) == before
    assert is_withdrawn(await team.seen(other.id))


@pytest.mark.parametrize("labels, prepared", [(READY, True), ((), True), ((), False)])
async def test_prepared_issue_that_left_the_milestone_is_deferred(team, labels, prepared):
    item = await (team.reserve() if prepared else team.add(status_note="Waiting for #40"))
    await team.change(item, AgentTeamPreset, backlog_milestone="V1")
    team.answer(labels=labels, milestone=V2)
    (ready, _), before = await team.reading(item), await team.seen(item)

    row = await team.withdraw(item, ready)
    assert is_released(row) and (row.dispatch_status, row.milestone_replaced_at) == ("pending", None)
    assert prepared or row == before

    async with team.store() as db:
        await github_watcher_service._reconcile_closed_issues(
            db, await team.scope_of(db, item), team.github.client, milestone="V1", ready=ready)
    row = await team.seen(item)
    assert (row.dispatch_status, row.status_note.split(".")[0]) == ("cancelled", "Deferred to V2")
    assert await team.withdrawn() == [] and await team.rows(MailMessage) == []


@pytest.mark.parametrize("winner", ["claim", "withdrawal"])
async def test_withdrawal_and_claim_race(team, monkeypatch, winner):
    """The other session commits after the loser's reading, directly before the loser's write."""
    item = await team.reserve()
    await team.staffed()
    team.answer()
    ready, _ = await team.reading(item)

    async def claim():
        async with team.store() as db:
            scope, row = await team.scope_of(db, item), await db.get(GithubWorkItem, item)
            return await claim_start(
                db, scope, row, owner_slot_id=row.owner_slot_id, routing_method="label", require_autonomy=False)

    owner, name, first = ((withdrawal, "release_unstarted", claim) if winner == "claim"
                          else (dispatch, "_lock_dispatch_team", lambda: team.withdraw(item, ready)))
    original, results = getattr(owner, name), []

    async def overtaken(*args, **kwargs):
        monkeypatch.setattr(owner, name, original)
        results.append(await first())
        return await original(*args, **kwargs)

    monkeypatch.setattr(owner, name, overtaken)
    if winner == "claim":
        row = await team.withdraw(item, ready)
        assert results == [True] and (row.dispatch_status, row.lease) == ("dispatched", "lease")
        assert await team.withdrawn() == [] and team.credentials.attempts == 0
    else:
        assert await claim() is False
        assert is_withdrawn(await team.seen(item)) and len(await team.withdrawn()) == 1


@pytest.mark.parametrize("moved", [False, True], ids=["withdrawal", "other-milestone"])
@pytest.mark.parametrize("change", ["newer-item", "other-repository", "credential", "hold"])
async def test_refused_release_keeps_the_reservation(team, monkeypatch, change, moved):
    item = await team.reserve()
    await team.change(item, AgentTeamPreset, backlog_milestone="V1" if moved else None)
    team.answer(milestone=V2 if moved else None)
    ready, _ = await team.reading(item)
    with monkeypatch.context() as patch:
        if change == "hold":
            patch.setattr(github_coordination_service, "hold_code", lambda: "external_hold")
        elif change == "newer-item":  # its issue changed again after this reading
            await team.change(item, github_updated_at=datetime(2026, 12, 1, 0, 0, 1))
        elif change == "other-repository":
            await team.change(item, TeamGithubScope, repo_name="Other")
        else:
            patch.setattr(team.credentials, "broken", True)
        row = await team.withdraw(item, ready)
        if change == "hold":  # the check before a start calls this function itself
            async with team.store() as db:
                assert not await withdrawal.withdraw_unstarted(
                    db, await team.scope_of(db, item), (await team.waiting(item)).reservation,
                    issue=ready.issue(1), observed_at=ready.read_started_at, reason="label_removed")
            assert await team.seen(item) == row
        assert (row.dispatch_status, row.lease, row.dispatch_nonce) == ("pending", "lease", "nonce")
        assert row.pending_reason == ("workspace_not_released" if change == "credential" else "leader_unavailable")
        assert await team.withdrawn() == []
    if change in ("hold", "credential"):
        row = await team.withdraw(item)
        assert is_released(row) and is_withdrawn(row) is not moved


async def test_retrospective_ignores_withdrawn_rows(team):
    item = await team.reserve()
    team.answer()
    await team.withdraw(item)

    event, = await team.withdrawn()
    async with team.store() as db:
        preset_id = (await team.scope_of(db, item)).preset_id
        attempts = await collect_team_attempts(
            db, preset_id, campaign_start=JANUARY, as_of=event.occurred_at + timedelta(minutes=1))
        assert (attempts.attempts, attempts.unattributed, attempts.unstable_items) == ([], [], set())
        campaign = SimpleNamespace(team_context_key=event.team_context_key, started_at=JANUARY, finished_at=None)
        assert await campaign_record_service.departures(db, campaign) == []
