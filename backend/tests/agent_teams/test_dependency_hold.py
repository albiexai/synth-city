"""DP-D9 (#2698): the decision whether a waiting item is held, its guarded write, and the release of its reservation.

Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, GithubRepositoryName, GithubWorkItem, GithubWorkspace, TeamGithubScope,
)
from app.services import github_coordination_service
from app.services.dependency_hold_service import load_waiting, release_held
from app.services.dependency_rules import from_json
from app.services.github_workspace_service import GithubWorkspaceCredentialRevokeError, github_workspace_service
from tests.agent_teams.test_delivery_records import JANUARY, _item
from tests.agent_teams.test_merge_proofs import _delivered, merged, sha
from tests.agent_teams.test_repository_identity import store  # noqa: F401 - the fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

HEAD = "e" * 40
RESERVED = {"dispatch_nonce": "nonce", "dispatch_attempt": 1, "dispatch_head_ref": "head", "dispatch_base_ref": "main",
            "routing_method": "label", "pending_reason": "leader_unavailable"}


@pytest_asyncio.fixture
async def factory(store, gated_github, monkeypatch):  # noqa: F811
    """Work items in a database, and rounds of the gate against the GitHub of the test."""
    credentials = SimpleNamespace(broken=False, attempts=0)

    async def revoke(*_args, **_kwargs):
        credentials.attempts += 1
        if credentials.broken:
            raise GithubWorkspaceCredentialRevokeError("Unable to revoke the workspace push credential")
        return True

    monkeypatch.setattr(github_workspace_service, "revoke_push_token", revoke)

    async def add(number=1, **values):
        item_id = await _item(store, number=number, status="pending")
        await change(item_id, **values)
        return item_id

    async def change(item_id, model=GithubWorkItem, **values):
        async with store.begin() as db:
            scope_id = await db.scalar(select(GithubWorkItem.scope_id).where(GithubWorkItem.id == item_id))
            await db.execute(update(model).where(
                model.id == (scope_id if model is TeamGithubScope else item_id)).values(id=model.id, **values))

    async def reserve(**values):
        """A prepared item that waits: it has a builder, an attempt and a workspace."""
        item_id = await add(**{**RESERVED, **values})
        async with store.begin() as db:
            item = await db.get(GithubWorkItem, item_id)
            slot = AgentTeamSlot(preset_id=(await db.get(TeamGithubScope, item.scope_id)).preset_id, position=1,
                                 display_name="Builder", provider="codex-cli", repo_id="app", repo_path="/fixture",
                                 repo_name="app")
            db.add_all([slot, GithubWorkspace(
                scope_id=item.scope_id, path=f"/nonexistent/{item_id}", leased_item_id=item_id,
                leased_at=JANUARY, lease_token="lease", push_token_expires_at=JANUARY)])
            await db.flush()
            item.owner_slot_id = slot.id
        return item_id

    async def seen(item_id):
        """The row, and the token of the workspace that it holds."""
        async with store() as db:
            row = (await db.execute(select(GithubWorkItem.__table__).where(GithubWorkItem.id == item_id))).one()
            lease = await db.scalar(select(GithubWorkspace.lease_token).where(
                GithubWorkspace.leased_item_id == item_id))
            return SimpleNamespace(**row._mapping, lease=lease)

    async def scope_of(db, item_id):
        scope = await db.get(TeamGithubScope, (await db.get(GithubWorkItem, item_id)).scope_id)
        await db.commit()
        return scope

    async def reading(item_id):
        async with store() as db:
            return await gated_github.read(db, await scope_of(db, item_id))

    async def poll(item_id, read=None):
        """One round for the team of the item. ``read``: with what an earlier ``reading`` found."""
        ready, links = read or await reading(item_id)
        async with store() as db:
            scope, gated_github.db = await scope_of(db, item_id), db
            await gated_github.gate.evaluate_scope(db, scope, gated_github.client, ready, links)
            assert not db.in_transaction()
        return await seen(item_id)

    async def waiting(item_id):
        async with store() as db:
            found, = await load_waiting(db, await scope_of(db, item_id))
            return found

    async def release(found, row):
        """Release what a round found, for the decision in ``row``. The result: was it released, and the row now."""
        async with store() as db:
            done = await release_held(db, await scope_of(db, row.id), found, from_json(row.dependency_hold))
        return done, await seen(row.id)

    yield SimpleNamespace(add=add, change=change, reserve=reserve, seen=seen, poll=poll, reading=reading, store=store,
                          waiting=waiting, release=release, github=gated_github, blocker=gated_github.blocker,
                          credentials=credentials)
    await gated_github.client._http.aclose()


def reason(row):
    return row.dependency_hold and from_json(row.dependency_hold).hold.reason


async def test_open_blocker_holds(factory):
    item = await factory.add(pending_reason="queued_slot_busy")
    factory.github.listed = {1: [factory.blocker(40)]}

    row = await factory.poll(item)

    assert (reason(row), row.dependency_hold["source"], row.status_note) == ("blocked", "poll", "Waiting for #40")
    assert (row.dispatch_status, row.pending_reason) == ("pending", None)
    assert row.dependency_checked_at == from_json(row.dependency_hold).observed_at


async def test_link_removed_releases_in_the_next_poll(factory):
    item = await factory.add()
    factory.github.listed = {1: [factory.blocker(40)]}
    held = await factory.poll(item)
    factory.github.listed = {1: []}

    row = await factory.poll(item)

    assert (row.dependency_hold, row.status_note) == (None, None)
    assert row.dependency_checked_at > held.dependency_checked_at


async def test_link_added_holds_in_the_next_poll(factory):
    item = await factory.add(status_note="Another note")
    factory.github.listed = {1: []}
    free = await factory.poll(item)
    assert (free.dependency_hold, free.status_note) == (None, "Another note") and free.dependency_checked_at
    factory.github.listed = {1: [factory.blocker(40)]}

    assert reason(await factory.poll(item)) == "blocked"


async def test_every_team_is_held(factory):
    items = [await factory.add(1), await factory.add(2)]  # each in a team of its own
    async with factory.store.begin() as db:
        await db.execute(update(AgentTeamPreset).values(dispatch_paused=True))
    factory.github.listed = {1: [factory.blocker(40)], 2: [factory.blocker(40)]}

    assert [reason(await factory.poll(item)) for item in items] == ["blocked", "blocked"]


async def test_links_failure_starts_items_without_links(factory):
    linked, unlinked = await factory.add(1), await factory.add(2)
    factory.github.listed = {1: [factory.blocker(40)], 2: []}
    factory.github.links_failure = httpx.Response(502)

    row, other = await factory.poll(linked), await factory.poll(unlinked)

    assert (reason(row), row.status_note) == ("links_unread", "Links not read")
    assert other.dependency_hold is None and other.dependency_checked_at


async def test_only_what_was_read_decides(factory):
    """An issue that the ready list does not hold has no links. A started item is not held by them."""
    absent, started, unreadable = (
        await factory.add(1), await factory.add(2, first_brief_at=JANUARY), await factory.add(3, first_brief_at=JANUARY))
    factory.github.listed = {2: [factory.blocker(40)]}
    factory.github.answers = {"/repos/Acme/App/issues/1": factory.github.issue(1, labels=()),
                              "/repos/Acme/App/issues/3": httpx.Response(502)}

    assert reason(await factory.poll(absent)) == "links_unread"
    row = await factory.poll(started)
    assert row.dependency_hold is None and row.dependency_checked_at
    assert (await factory.poll(unreadable)).dependency_checked_at is None


async def test_links_of_another_repository_are_not_used(factory):
    item = await factory.add()
    factory.github.listed = {1: []}
    read = await factory.reading(item)
    await factory.change(item, TeamGithubScope, repo_name="Moved")
    factory.github.answers = {"/repos/Acme/Moved": httpx.Response(502)}

    assert reason(await factory.poll(item, read)) == "links_unread"


def _compared(number):
    """GitHub's answer that the base branch has the merge of this pull request."""
    path = f"/repos/Acme/App/compare/{sha(number)}...{HEAD}"
    return {path: {"url": f"https://api.github.com{path}", "base_commit": {"sha": sha(number)},
                   "merge_base_commit": {"sha": sha(number)}, "status": "ahead"}}


@pytest.mark.parametrize("change, pull, expected", [("merge", 40, None), ("new-work", 41, "blocked")])
async def test_merge_during_the_evaluation_uses_the_second_read(factory, change, pull, expected):
    """Before the requests #40 is unproven, or done. The facts after them decide."""
    item = await factory.add()
    await _item(factory.store, pull=pull, number=pull)
    factory.github.listed = {1: [factory.blocker(number, "CLOSED", "COMPLETED") for number in {40, pull}]}
    factory.github.answers = {f"/repos/acme/app/pulls/{pull}": {
        "number": pull, "base": {"repo": {"full_name": "Acme/App"}}, **merged(sha(pull))}, **_compared(pull)}
    if change == "new-work":
        factory.github.during["/pulls/41"] = lambda: _item(factory.store, status="dispatched")

    assert reason(await factory.poll(item)) == expected
    assert f"/repos/acme/app/pulls/{pull}" in factory.github.sent


@pytest.mark.parametrize("older", ["held", "free"])
async def test_slow_poll_never_replaces_a_newer_decision(factory, older):
    item = await factory.reserve()
    answers = {"held": {1: [factory.blocker(40)]}, "free": {1: []}}
    factory.github.listed = answers.pop(older)
    slow = await factory.reading(item)
    factory.github.listed, = answers.values()
    read = await factory.reading(item)
    newer = await factory.poll(item, read)
    assert (reason(newer), newer.lease) == ((None, "lease") if older == "held" else ("blocked", None))

    assert await factory.poll(item, slow) == newer
    assert await factory.poll(item, (read[0], slow[1])) == newer  # the same time is not later
    assert (await factory.poll(item)).dependency_checked_at > newer.dependency_checked_at


@pytest.mark.parametrize("model, values", [
    pytest.param(GithubWorkItem, {"dispatch_status": "dispatched"}, id="claimed"),
    pytest.param(GithubWorkItem, {"dispatch_status": "cancelled"}, id="stopped"),
    pytest.param(GithubWorkItem, {"milestone_replaced_at": JANUARY}, id="replaced"),
    pytest.param(GithubWorkItem, {"dispatch_nonce": "another"}, id="another-attempt"),
    pytest.param(GithubWorkItem, {"first_brief_at": JANUARY}, id="started"),
    pytest.param(GithubWorkItem, {"retry_requested_at": JANUARY}, id="retry"),
    pytest.param(GithubWorkItem, {"attention_disposition": {"kind": "waiting", "audit_event_id": 7}}, id="mark"),
    pytest.param(TeamGithubScope, {"repo_owner": "Other"}, id="owner"),
    pytest.param(TeamGithubScope, {"repo_name": "Other"}, id="name"),
    pytest.param(TeamGithubScope, {"base_ref": "release/v9"}, id="base"),
])
async def test_changed_item_mark_or_base_is_not_written(factory, model, values):
    item = await factory.reserve()
    factory.github.listed = {1: [factory.blocker(40)]}
    changed = []

    async def change():
        await factory.change(item, model, **values)
        changed.append(await factory.seen(item))

    factory.github.during["/git/ref/"] = change

    assert [await factory.poll(item)] == changed
    assert changed[0].lease == "lease" and factory.credentials.attempts == 0


async def test_preserved_stopped_attempt_stays_stopped(factory):
    item = await factory.reserve(dispatch_status="escalated", retry_requested_at=JANUARY)
    factory.github.listed = {1: [factory.blocker(40)]}
    before = await factory.seen(item)

    assert await factory.poll(item) == before


def is_released(row):
    return (row.lease, row.owner_slot_id, row.dispatch_nonce, row.dispatch_head_ref) == (None, None, None, None)


async def test_held_prepared_item_is_released(factory):
    item = await factory.reserve()
    factory.github.listed = {1: []}
    assert (await factory.poll(item)).lease == "lease"
    factory.github.listed = {1: [factory.blocker(40)]}

    row = await factory.poll(item)

    assert is_released(row) and (reason(row), row.status_note) == ("blocked", "Waiting for #40")
    assert (row.dispatch_status, row.pending_reason) == ("pending", None)


@pytest_asyncio.fixture
async def unreleased(factory):
    """A held item whose credential could not be revoked, so that it still has its reservation."""
    item = await factory.reserve()
    factory.github.listed = {1: [factory.blocker(40)]}
    factory.credentials.broken = True
    row = await factory.poll(item)
    factory.credentials.broken = False
    assert (reason(row), row.lease, row.pending_reason) == ("blocked", "lease", "workspace_not_released")
    assert row.status_note == "Unable to revoke the workspace push credential"
    return row


async def test_failed_release_is_retried_in_the_next_round(factory, unreleased):
    row = await factory.poll(unreleased.id)

    assert is_released(row)
    assert (reason(row), row.pending_reason, row.status_note) == ("blocked", None, "Waiting for #40")


@pytest.mark.parametrize("change", ["freed", "newer-hold", "another-lease", "started", "retry"])
async def test_release_needs_the_same_hold_and_reservation_and_an_unstarted_item(factory, unreleased, change):
    found = await factory.waiting(unreleased.id)
    if change == "another-lease":
        async with factory.store.begin() as db:
            await db.execute(update(GithubWorkspace).values(lease_token="another"))
    else:
        await factory.change(unreleased.id, **{
            "freed": {"dependency_hold": None}, "started": {"first_brief_at": JANUARY},
            "retry": {"retry_requested_at": JANUARY},
            "newer-hold": {"dependency_checked_at": unreleased.dependency_checked_at + timedelta(seconds=1)}}[change])
    before = await factory.seen(unreleased.id)

    assert await factory.release(found, unreleased) == (False, before)
    if change == "started":
        row = await factory.poll(unreleased.id)
        assert (row.lease, row.dispatch_nonce, row.dependency_hold) == ("lease", "nonce", None)
    assert factory.credentials.attempts == 1


async def test_nothing_is_released_under_an_operator_hold(factory, unreleased, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(github_coordination_service, "hold_code", lambda: "external_hold")
        row = await factory.poll(unreleased.id)
    assert (reason(row), row.lease, row.dispatch_nonce) == ("blocked", "lease", "nonce")
    assert (row.pending_reason, row.status_note) == (unreleased.pending_reason, unreleased.status_note)
    assert row.dependency_checked_at > unreleased.dependency_checked_at and factory.credentials.attempts == 1

    assert is_released(await factory.poll(unreleased.id))


async def test_repeat_after_a_successful_release_does_nothing(factory):
    item = await factory.reserve()
    factory.github.listed = {1: [factory.blocker(40)]}
    found, released = await factory.waiting(item), await factory.poll(item)
    assert is_released(released)

    assert await factory.release(found, released) == (False, released)
    assert (await factory.poll(item)).updated_at == released.updated_at
    assert factory.credentials.attempts == 1


@pytest.mark.parametrize("later_note", [None, "Another note"])
async def test_status_note_hides_a_blocker_in_another_repository(factory, later_note):
    item = await factory.add()
    factory.github.listed = {1: [factory.blocker(40, repository="Acme/Secret", repository_id=2)]}
    row = await factory.poll(item)
    assert row.status_note == "Waiting for an issue in another repository"
    if later_note:
        await factory.change(item, status_note=later_note)
    factory.github.listed = {1: []}

    assert (await factory.poll(item)).status_note == later_note


@pytest.mark.parametrize("conflict", [True, False], ids=["recorded", "not-yet-recorded"])
async def test_status_note_hides_a_repository_that_took_over_the_name(factory, conflict):
    """The scope and the blocker have the same name and number now, but the items are perhaps of the old repository.

    The stored number is older than an hour, so the round asks GitHub for the number of the scope's name.
    """
    async with factory.store.begin() as db:
        db.add(GithubRepositoryName(name="acme/app", repository_id=999, conflict=conflict, checked_at=JANUARY))
    item = await factory.reserve()
    factory.github.listed = {1: [factory.blocker(40)]}
    row = await factory.poll(item)
    assert row.status_note == "Waiting for an issue in another repository" and is_released(row)


async def test_one_round_has_one_request_limit(factory):
    """The look-up of the target, its redirect and the comparisons share the 50 requests of a round."""
    item, numbers = await factory.add(), range(100, 150)
    await factory.change(item, TeamGithubScope, base_ref="main")
    await _delivered(factory.store, numbers)
    factory.github.listed = {1: [factory.blocker(number, "CLOSED", "COMPLETED") for number in numbers]}
    factory.github.answers = {path: answer for number in numbers for path, answer in _compared(number).items()} | {
        "/repos/Acme/App": httpx.Response(301, headers={"location": "https://api.github.com/repositories/1"}),
        "/repositories/1": {"id": 1, "full_name": "Acme/App"}}
    read = await factory.reading(item)
    factory.github.sent.clear()

    assert reason(await factory.poll(item, read)) == "merge_unproven"
    assert len(factory.github.sent) == 50 and factory.github.sent[:2] == ["/repos/Acme/App", "/repositories/1"]
