"""#2719: the chain A, B, C, D of blocked issues, with C split by hand, from the first poll to the last delivery."""
from datetime import datetime, timedelta
from time import monotonic

import pytest
from sqlalchemy import update

from app.models.database import GithubWorkItem, GithubWorkspace
from app.services import github_dispatch_service as dispatch
from app.services.github_workspace_service import github_workspace_service
from tests.agent_teams.dependency_world import Killed, git, store, world  # noqa: F401 - the fixtures

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

A, B, C, D, C1, C2 = range(1, 7)


def chain(github):
    """B is blocked by A, C by B and D by C. All four have the ready label."""
    github.create(A)
    github.create(B, A)
    github.create(C, B)
    github.create(D, C)


async def test_chain(world):  # noqa: F811
    chain(world.github)
    assert await world.poll() == [A]
    assert world.held(await world.rows()) == {
        B: ("blocked", [A]), C: ("blocked", [B]), D: ("blocked", [C])}
    for done, following in ((A, B), (B, C), (C, D)):
        await world.deliver(done)
        assert await world.poll() == []  # this poll records the merge, after its dispatch
        assert await world.poll() == [following]
    await world.deliver(D)
    await world.poll()
    assert world.count == (4, 4)


async def deliver_and_start(world, done):  # noqa: F811
    """Merge the work of ``done``. One poll records the merge, after its dispatch; the next one starts what it freed."""
    await world.deliver(done)
    assert await world.poll() == []
    return await world.poll()


async def test_split_by_hand(world):  # noqa: F811
    github = world.github
    chain(github)
    await world.poll()
    assert await deliver_and_start(world, A) == [B]
    github.create(C1, B, ready=False)
    github.create(C2, C1, ready=False)
    github.change(C, blockers=[B, C1, C2])
    assert await world.poll() == []
    github.label(C1)
    github.label(C2)
    github.label(C, False)
    assert await world.poll() == []
    rows = await world.rows()
    assert (rows[C].dispatch_status, rows[C].owner_slot_id) == ("cancelled", None)  # withdrawn
    assert world.held(rows) == {C1: ("blocked", [B]), C2: ("blocked", [C1]), D: ("blocked", [C])}
    assert await deliver_and_start(world, B) == [C1]
    assert world.held(await world.rows())[D] == ("blocked", [C])
    assert await deliver_and_start(world, C1) == [C2]
    assert await deliver_and_start(world, C2) == []
    assert world.held(await world.rows()) == {D: ("blocked", [C])}
    assert [(each["reason"], each["issue_numbers"], each["text"]) for each in world.problems] == [
        ("label_missing", [C], f"#{C} has no ready label and #{D} waits for it")]
    assert world.count == (4, 6)  # C is open, so it is still to do
    github.close(C)
    assert await world.poll() == [D]
    assert world.count == (4, 5)  # C is closed without a delivery: it is left out of the count and holds nothing


@pytest.mark.parametrize("closed_as", ["completed", "duplicate"])
async def test_reopened_blocker(world, closed_as):  # noqa: F811
    github = world.github
    github.create(A)
    github.create(B, A)
    await world.poll()
    assert await deliver_and_start(world, A) == [B]
    await world.deliver(B)
    github.lost_close.add(B)
    await world.poll()  # records the merge
    await world.poll()  # the closing job closes B and loses the reply
    assert github.issues[B].state == "closed" and not github.lost_close  # closed, and the reply never arrived
    github.reopen(B)
    github.create(C1, B)
    assert await world.poll() == []  # the closing job runs again here
    assert await world.poll() == []
    assert github.issues[B].state == "open"
    assert world.held(await world.rows()) == {C1: ("blocker_reopened", [B])}
    assert [each["text"] for each in world.problems] == [f"#{B} was reopened"]
    github.close(B, closed_as)
    started = await world.poll()
    if closed_as == "completed":
        assert started == [C1]
    else:
        assert started == [] and world.held(await world.rows()) == {C1: ("blocker_cancelled", [B])}


async def test_branch_moved_back(world, monkeypatch):  # noqa: F811
    chain(world.github)
    await world.poll()
    start = git(world.origin, "rev-parse", "main")
    merge = await world.deliver(A)
    await world.poll()  # records the merge
    acquire = github_workspace_service.acquire

    async def move_back(*args, **kwargs):  # after the gate read the branch, and before the workspace fetches it
        git(world.origin, "reset", "--quiet", "--hard", start)
        return await acquire(*args, **kwargs)

    monkeypatch.setattr(github_workspace_service, "acquire", move_back)
    for _ in range(2):  # the prepared workspace refuses it, and then the gate does
        assert await world.poll() == []
        assert world.held(await world.rows())[B] == ("merge_not_in_base", [A])
    monkeypatch.setattr(github_workspace_service, "acquire", acquire)
    git(world.origin, "reset", "--quiet", "--hard", merge)
    assert await world.poll() == [B]


async def test_restart_at_each_step(world, monkeypatch):  # noqa: F811
    chain(world.github)

    async def fresh_poll():
        world.restart()
        return await world.poll()

    assert await fresh_poll() == [A]
    for done, following in ((A, B), (B, C)):
        await world.deliver(done)
        assert await fresh_poll() == []
        assert await fresh_poll() == [following]
    await world.deliver(C)
    assert await fresh_poll() == []

    async def die(*_args, **_kwargs):
        raise Killed

    configure = github_workspace_service.configure_dispatch_worktree
    monkeypatch.setattr(github_workspace_service, "configure_dispatch_worktree", die)
    with pytest.raises(Killed):  # the claim of D and its workspace are stored; no brief is
        await fresh_poll()
    monkeypatch.setattr(github_workspace_service, "configure_dispatch_worktree", configure)
    claim = (await world.rows())[D]
    assert claim.owner_slot_id is not None and claim.first_brief_at is None
    # No memory from the old controller: both the reservation and the new
    # controller's uptime must reach the restart grace before giving it back.
    monkeypatch.setattr(dispatch, "_LOCAL_CLAIMS", {})
    monkeypatch.setattr(dispatch, "_CONTROLLER_STARTED", monotonic())
    async with world.maker.begin() as db:
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == claim.id).values(
            dispatched_at=datetime.utcnow() - timedelta(hours=5)))
        await db.execute(update(GithubWorkspace).where(GithubWorkspace.leased_item_id == claim.id).values(
            leased_at=datetime.utcnow() - timedelta(hours=5)))
    assert await fresh_poll() == []
    after = (await world.rows())[D]
    assert (after.dispatch_status, after.owner_slot_id, after.first_brief_at) == ("dispatched", claim.owner_slot_id, None)
    monkeypatch.setattr(dispatch, "_CONTROLLER_STARTED", monotonic() - 5 * 3600)
    async with world.maker.begin() as db:
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == claim.id).values(
            dispatched_at=datetime.utcnow()))
    assert await fresh_poll() == []
    async with world.maker.begin() as db:
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == claim.id).values(
            dispatched_at=datetime.utcnow() - timedelta(hours=5)))
    assert await fresh_poll() == []
    after = (await world.rows())[D]
    assert (after.dispatch_status, after.owner_slot_id, after.first_brief_at) == ("pending", None, None)
    assert await fresh_poll() == [D]
    assert await fresh_poll() == []
    assert world.launched == [A, B, C, D] and world.count == (3, 4)
