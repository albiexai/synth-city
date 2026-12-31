"""#3543, #3544: two factories on one repository, in whole rounds of the scheduler: the labels and the branch names.

Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.models.database import (
    AgentTeamSlot, GithubWorkItem, GithubWorkspace, MailMessage, MailTeamMember, TeamGithubScope,
)
from app.services.github_dispatch_service import github_dispatch_service
from app.services.instance_identity import read_factory_instance_id
from app.services.operations_health_service import operations_health_service
from tests.agent_teams.test_delivery_records import JANUARY
from tests.agent_teams.test_dependency_poll import AREA, READY, make_team, states, team  # noqa: F401 - with the fixture
from tests.agent_teams.test_dependency_start_dispatch import after_the_poll, checks, labels, lease
from tests.agent_teams.test_github_dispatch_service import (  # noqa: F401 - the fixtures
    host_has_enough_memory, no_discovered_panes,
)
from tests.agent_teams.test_repository_identity import open_store, store  # noqa: F401 - with the fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

THEIRS = "their-ready"
WAITS = ("pending", "other_factory_label",
         "This issue also has the ready label of another factory. Remove one of the two.", None, None)


def seen(row):
    return row.dispatch_status, row.pending_reason, row.status_note, row.owner_slot_id, row.first_brief_at


async def setting(team, *names):  # noqa: F811
    await team.change(TeamGithubScope, team.ids.scope, other_ready_labels=list(names))


@pytest_asyncio.fixture
async def other_factory(team, tmp_path, monkeypatch):  # noqa: F811
    """A second controller with its own database and label, on the same GitHub."""
    async with open_store(tmp_path / "other.db") as other_store:
        other = await make_team(other_store, team.github, monkeypatch)
        await other.change(TeamGithubScope, other.ids.scope, dispatch_label=THEIRS)
        yield other


@pytest.mark.parametrize("ours, theirs, starts", [
    ([THEIRS], [], (False, True)), ([], [READY], (True, False)), ([THEIRS], [READY], (False, False)),
    ([], [], (True, True)), (["third", "THEIR-Ready"], [], (False, True)),
], ids=["ours", "theirs", "both", "neither", "upper-case"])
async def test_two_controllers_and_one_github(team, other_factory, monkeypatch, ours, theirs, starts):  # noqa: F811
    """Issue 2 has only our label and issue 3 only theirs, so the setting holds nothing else."""
    await setting(team, *ours)
    await setting(other_factory, *theirs)
    team.github.listed = {1: [], 2: [], 3: []}
    team.github.changes[1] = labels(READY, THEIRS, AREA)
    team.github.changes[3] = labels(THEIRS, AREA)

    for controller, begins, own in ((team, starts[0], 2), (other_factory, starts[1], 3)):
        monkeypatch.setattr(operations_health_service, "_session", controller.store)
        rows = await controller.poll()
        if begins:
            assert states(rows) == {1: "dispatched", own: "pending"} and rows[1].first_brief_at
        else:
            assert seen(rows[1]) == WAITS and states(rows)[own] == "dispatched"
            assert checks(controller) == [f"/repos/Acme/App/issues/{own}"]  # the poll knew it already


async def test_label_added_between_poll_and_start(team):  # noqa: F811
    """The next issue gets the builder and the workspace in the same round."""
    await setting(team, THEIRS)
    await team.reserve(1)
    team.github.listed = {1: [], 2: []}
    after_the_poll(team, **labels(READY, AREA, THEIRS.upper()))

    rows = await team.poll()

    assert seen(rows[1]) == WAITS and rows[1].dispatch_nonce is None
    assert states(rows)[2] == "dispatched" and (await lease(team)).leased_item_id == rows[2].id


@pytest.mark.parametrize("cause", ["label", "setting"])
async def test_the_wait_ends_with_its_cause(team, cause):  # noqa: F811
    """What the item had reserved is given back once, and an unchanged item does not look changed."""
    await setting(team, THEIRS)
    await team.reserve(1)
    team.github.listed = {1: []}
    team.github.changes[1] = labels(READY, THEIRS, AREA)
    first = (await team.poll())[1]
    assert seen(first) == WAITS and first.dispatch_nonce is None and await lease(team) == (None, None)

    assert (await team.poll())[1].updated_at == first.updated_at

    if cause == "label":
        team.github.changes[1] = labels(READY, AREA)
    else:
        await setting(team)
    row = (await team.poll())[1]
    assert (row.dispatch_status, row.pending_reason) == ("dispatched", None) and "another factory" not in row.status_note


@pytest.mark.parametrize("status", ["pending", "escalated", "ready_for_review", "merged"])
async def test_begun_work_goes_on_and_the_leader_gets_one_message(team, status):  # noqa: F811
    """Also when the Leader is there only later, and when the label goes away and comes back."""
    await setting(team, THEIRS)
    await team.reserve(1)
    item = (await team.seen())[1]
    await team.change(GithubWorkItem, item.id, first_brief_at=JANUARY, dispatch_status=status)
    async with team.store.begin() as db:
        leader = MailTeamMember(identity_key="leader", repo_id="app", repo_path="/fixture", repo_name="app",
                                display_name="Leader", team_slot_id=team.ids.leader)
        db.add(leader)
        await db.flush()
        leader_id = leader.id
    await team.change(AgentTeamSlot, team.ids.leader, enabled=False)
    team.github.listed = {1: []}

    async def messages():
        async with team.store() as db:
            return (await db.execute(select(MailMessage.recipient_member_id, MailMessage.subject).where(
                func.lower(MailMessage.subject).contains("another factory")))).all()

    team.github.changes[1] = labels(READY, THEIRS, AREA)
    row = (await team.poll())[1]
    assert (row.dispatch_status, row.dispatch_nonce, await messages()) == (status, "nonce", [])

    await team.change(AgentTeamSlot, team.ids.leader, enabled=True)
    for names in ((READY, THEIRS, AREA), (READY, AREA), (READY, THEIRS, AREA)):
        team.github.changes[1] = labels(*names)
        row = (await team.poll())[1]

    assert row.dispatch_status == ("dispatched" if status == "pending" else status)
    assert await messages() == ([] if status == "merged" else [
        (leader_id, "Issue #1 also has the ready label of another factory")])
    assert (await lease(team)).leased_item_id == item.id


async def characters(controller):
    async with controller.store() as db:
        return (await read_factory_instance_id(db)).hex[:6]


@pytest.mark.parametrize("ours, theirs", [
    ([THEIRS], [READY]), ([THEIRS], []), ([], [READY]), ([], []),
], ids=["both", "ours", "theirs", "neither"])
async def test_the_same_numbers_in_two_factories(team, other_factory, monkeypatch, ours, theirs):  # noqa: F811
    """Issue 1 begins here. Later its label gives it to the other factory, which has the same numbers."""
    await setting(team, *ours)
    await setting(other_factory, *theirs)
    assert team.ids == other_factory.ids and await characters(team) != await characters(other_factory)
    names = set()
    for controller, label, others in ((team, READY, ours), (other_factory, THEIRS, theirs)):
        monkeypatch.setattr(operations_health_service, "_session", controller.store)
        controller.github.listed = {1: []}
        controller.github.changes[1] = labels(label, AREA)

        row = (await controller.poll())[1]

        factory = f"{await characters(controller)}/" if others else ""
        name = f"deck/{factory}slot-{controller.ids.builder}/issue-1-g1"
        assert (row.dispatch_status, row.dispatch_attempt, row.dispatch_head_ref) == ("dispatched", 1, name)
        async with controller.store() as db:
            brief = await db.scalar(select(MailMessage.body_markdown).where(MailMessage.subject.contains("issue #1")))
        assert f"`git switch -c {name}`" in brief
        names.add(name)
    assert len(names) == (2 if ours or theirs else 1)  # without the setting: the clash that it prevents


@pytest.mark.parametrize("before, after", [([], [THEIRS]), ([THEIRS], [])], ids=["set", "removed"])
async def test_prepared_work_keeps_its_branch_and_a_retry_gets_the_present_form(team, before, after):  # noqa: F811
    slot, factory = f"slot-{team.ids.builder}/issue-1-g", await characters(team)
    old, new = (f"deck/{factory}/{slot}" if names else f"deck/{slot}" for names in (before, after))
    await setting(team, *after)
    await team.reserve(1)
    item_id = (await team.seen())[1].id
    await team.change(GithubWorkItem, item_id, dispatch_head_ref=f"{old}1")
    team.github.listed = {1: []}

    row = (await team.poll())[1]
    assert (row.dispatch_status, row.dispatch_nonce, row.dispatch_head_ref) == ("dispatched", "nonce", f"{old}1")

    await team.change(GithubWorkspace, team.ids.workspace, leased_item_id=None, leased_at=None, lease_token=None)
    async with team.store() as db:
        await github_dispatch_service.reset_for_retry(db, await db.get(GithubWorkItem, item_id))
        await db.commit()
    row = (await team.poll())[1]
    assert (row.dispatch_status, row.dispatch_attempt, row.dispatch_head_ref) == ("dispatched", 2, f"{new}2")
