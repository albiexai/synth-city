"""DP-D14a (#2704): the issues that wait for each other, and the finding for links that stay unreadable.

Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select, update

from app.models.database import (
    AgentTeamPreset, DependencyDisplayDecision, GithubWorkItem, MailExternalActor, MailMessage, OperationsFinding,
    TeamGithubScope,
)
from app.services.agent_team_supervisor_service import is_supervisor_message
from app.services.dependency_display_service import load_cycles, load_display
from app.services.dependency_rules import BaseTarget, BlockerFacts, evaluate, find_cycles, to_json
from app.services.issue_links_service import Blocker, IssueLinks
from app.services.operations_health_service import DEPENDENCY_LINKS_UNREADABLE, operations_health_service
from tests.agent_teams.test_delivery_records import JANUARY, _item
from tests.agent_teams.test_dependency_display import factory as campaign  # noqa: F401 - the fixture
from tests.agent_teams.test_dependency_hold import factory, reason  # noqa: F401 - the fixture
from tests.agent_teams.test_repository_identity import store  # noqa: F401 - the fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

APP, LIB = "acme/app", "acme/lib"
LATER = JANUARY + timedelta(minutes=1)


def app(*numbers):
    return tuple((APP, number) for number in numbers)


async def test_cycle_of_two_and_three():
    assert find_cycles({(APP, 2): app(1), (APP, 1): app(2)}) == [app(1, 2)]
    assert find_cycles({(APP, 7): app(5), (APP, 5): app(6), (APP, 6): app(7, 9)}) == [app(5, 6, 7)]


async def test_self_link():
    assert find_cycles({(APP, 1): app(1, 2), (APP, 2): app(3)}) == [app(1)]


async def test_two_cycles_are_two_entries():
    """A link from one to the other joins them only when there is also a way back."""
    edges = {(APP, 8): app(9), (APP, 9): app(8, 1), (APP, 1): app(2), (APP, 2): app(1)}
    assert find_cycles(edges) == find_cycles(dict(reversed(edges.items()))) == [app(1, 2), app(8, 9)]
    assert find_cycles({**edges, (APP, 2): app(1, 8)}) == [app(1, 2, 8, 9)]


async def test_1000_issue_line_does_not_overflow():
    line = {(APP, number): app(number + 1) for number in range(1, 1001)}
    assert find_cycles(line) == []
    assert find_cycles({**line, (APP, 1001): app(1)}) == [app(*range(1, 1002))]


def judged(issue, *blockers, done=(), name=APP, status="read", at=JANUARY):
    """The decision for an issue of ``name``. A blocker is a number of the same repository, or a whole ``Blocker``."""
    links = [each if isinstance(each, Blocker) else Blocker(
        name, 1, each, "Fixture", "closed" if each in done else "open", "COMPLETED" if each in done else None)
        for each in (*blockers, *done)]
    facts = {(each.repository, each.number): BlockerFacts(False, "none", None, frozenset(), None, False, closing=())
             for each in links}
    return evaluate((name, issue), BaseTarget(name, 1 if name == APP else 2, "main", "e" * 40),
                    IssueLinks((name, issue), status, status == "read", len(links), tuple(links), at), None, facts,
                    started=False, observed_at=at)


async def _show(store, scope_id, *decisions):  # noqa: F811
    """Store what the reading job decided for the pages."""
    async with store.begin() as db:
        scope = await db.get(TeamGithubScope, scope_id)
        scope.repo_owner, scope.repo_name = decisions[0].issue[0].split("/")
        db.add_all(DependencyDisplayDecision(
            scope_id=scope_id, issue_number=each.issue[1], observed_at=each.observed_at,
            evaluation={**to_json(each), "base_ref": scope.base_ref}) for each in decisions)


async def _team(store, number=1, **values):  # noqa: F811
    """A team with one waiting item. Its scope and the item."""
    item_id = await _item(store, number=number, status="pending")
    async with store.begin() as db:
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id).values(id=item_id, **values))
        return await db.scalar(select(GithubWorkItem.scope_id).where(GithubWorkItem.id == item_id)), item_id


async def _cycles(store, *scope_ids):  # noqa: F811
    """The cycles with an issue of these scopes. They come from the decisions of every scope."""
    async with store() as db:
        cycles = await load_cycles(db, await load_display(db, (await db.scalars(select(TeamGithubScope.id))).all()))
    assert all(number in {each for _, each in cycle.issues} for (_, number), cycle in cycles.items())
    return sorted({cycle.issues for (scope_id, _), cycle in cycles.items() if scope_id in scope_ids})


async def test_done_blocker_breaks_the_cycle(store):  # noqa: F811
    """#2 is done for #1, and its own older decision is still there."""
    scope, _ = await _team(store)
    await _show(store, scope, judged(1, 9, done=[2]), judged(2, 1))
    assert await _cycles(store, scope) == []


async def test_cycle_through_a_closed_stopped_item(campaign):  # noqa: F811
    """GitHub says that #2 is completed, but its work in the factory is not finished. #4 is no part of the cycle."""
    scope = await campaign.team()
    campaign.github.add(1, 2)
    campaign.github.add(2, 1, state="closed", reason="completed")
    campaign.github.add(4, 1)
    await campaign.item(scope, 2, "failed", first_brief_at=JANUARY)

    await campaign.poll()

    assert await _cycles(campaign.store, scope) == [app(1, 2)]
    await campaign.item(scope, 2, "completed")
    await campaign.poll(timedelta(minutes=10))
    assert await _cycles(campaign.store, scope) == []


async def test_issue_behind_a_cycle_waits_for_it(campaign):  # noqa: F811
    scope = await campaign.team()
    for number, blocker in ((1, 2), (2, 1), (3, 1)):
        campaign.github.add(number, blocker)

    await campaign.poll()

    assert await campaign.decisions(scope) == {(scope, number): "blocked" for number in (1, 2, 3)}
    assert await _cycles(campaign.store, scope) == [app(1, 2)]


@pytest.mark.parametrize("poll, values, found", [
    pytest.param(judged(1, 3, at=LATER), {}, [], id="newer-hold-for-another-issue"),
    pytest.param(judged(1, 2, 3, at=LATER), {}, [app(1, 2)], id="newer-hold"),
    pytest.param(judged(1, 3, at=JANUARY - timedelta(minutes=1)), {}, [app(1, 2)], id="older-hold"),
    pytest.param(None, {}, [], id="newer-poll-without-a-hold"),
    pytest.param(None, {"first_brief_at": JANUARY}, [app(1, 2)], id="started"),
    pytest.param(judged(1, status="unread", at=LATER), {}, [app(1, 2)], id="links-not-read"),
    pytest.param(judged(1, 3, at=LATER), {"dispatch_status": "completed"}, [app(1, 2)], id="finished"),
    pytest.param(judged(1, 3, at=LATER), {"milestone_replaced_at": JANUARY}, [app(1, 2)], id="replaced"),
])
async def test_the_newer_decision_counts(store, poll, values, found):  # noqa: F811
    """The pages know that #1 and #2 wait for each other. ``poll``: what the gate then stored for #1."""
    scope, _ = await _team(store, **{
        "dependency_hold": poll and to_json(poll),
        "dependency_checked_at": poll.observed_at if poll else LATER, **values})
    await _show(store, scope, judged(1, 2), judged(2, 1))
    assert await _cycles(store, scope) == found


async def test_cycle_through_the_repository_of_another_team(store):  # noqa: F811
    """GitHub names the repository of #1 as it is called now. Its scope still has the old name."""
    (first, _), (second, _), (third, _) = [await _team(store, number) for number in (1, 2, 3)]
    await _show(store, first, judged(1, Blocker(LIB, 2, 2, "Fixture", "open", None)))
    await _show(store, second, judged(2, Blocker("acme/renamed", 1, 1, "Fixture", "open", None), name=LIB))
    await _show(store, third, judged(3, 1))
    cycle = [((APP, 1), (LIB, 2))]
    assert [await _cycles(store, *scopes) for scopes in ([first], [second], [first, second], [third], [])] == [
        cycle, cycle, cycle, [], []]
    async with store() as db:  # each issue keeps the name and the number that GitHub gave for it
        found = (await load_cycles(db, await load_display(db, [first, second])))[first, 1]
    assert [{(link.repository, link.repository_id) for link in links} for links in found.links] == [
        {("acme/renamed", 1)}, {(LIB, 2)}]


async def test_a_large_cycle_is_built_once(store):  # noqa: F811
    """Its members share one ``Cycle``, so what is stored grows with the number of issues, not with its square."""
    scope, _ = await _team(store)
    size = 200
    await _show(store, scope, *(judged(number, number % size + 1) for number in range(1, size + 1)))
    async with store() as db:
        cycles = await load_cycles(db, await load_display(db, [scope]))
    assert len(cycles) == size and len({id(cycle) for cycle in cycles.values()}) == 1


@pytest.fixture
def unread(monkeypatch):
    monkeypatch.setattr(operations_health_service, "_unread_links", {})
    return httpx.Response(502)


async def _findings(factory):  # noqa: F811
    async with factory.store() as db:
        return list(await db.scalars(select(OperationsFinding).where(
            OperationsFinding.kind == DEPENDENCY_LINKS_UNREADABLE).order_by(OperationsFinding.id)))


async def _polls(factory, item, count, failure):  # noqa: F811
    factory.github.links_failure = failure
    return [await factory.poll(item) for _ in range(count)][-1]


async def test_finding_opens_after_five_polls_and_closes(factory, unread, monkeypatch):  # noqa: F811
    """The fifth poll opens it and the first that reads all closes it, each before that poll ends."""
    item = await factory.add()
    async with factory.store.begin() as db:
        actor = MailExternalActor(actor_key="fixture", display_name="Fixture", token_hash="fixture")
        db.add(actor)
        await db.flush()
        (await db.scalar(select(AgentTeamPreset))).supervisor_actor_id = actor.id
    factory.github.listed = {1: [factory.blocker(40)]}

    def session():
        assert not factory.github.db.in_transaction()  # the recorder writes while the poll holds nothing
        return factory.store()

    monkeypatch.setattr(operations_health_service, "_session", session)

    assert reason(await _polls(factory, item, 4, unread)) == "links_unread"
    assert await _findings(factory) == []
    await _polls(factory, item, 1, unread)
    finding, = await _findings(factory)
    assert (finding.status, finding.occurrences) == ("open", 1) and "#1." in finding.detail
    async with factory.store() as db:
        notice, = await db.scalars(select(MailMessage))
    assert notice.payload["finding_id"] == finding.id and is_supervisor_message(notice)

    operations_health_service._unread_links.clear()  # a restart
    await _polls(factory, item, 1, unread)
    assert [(each.status, each.occurrences) for each in await _findings(factory)] == [("open", 2)]
    await _polls(factory, item, 1, None)
    assert [each.status for each in await _findings(factory)] == ["resolved"]


async def test_one_bad_poll_is_quiet(factory, unread):  # noqa: F811
    """A poll that reads all starts the count again."""
    item = await factory.add()
    factory.github.listed = {1: [factory.blocker(40)]}
    for count, failure in ((1, unread), (1, None), (4, unread), (1, None), (4, unread)):
        await _polls(factory, item, count, failure)
    assert await _findings(factory) == []


@pytest.mark.parametrize("answer, values, opens", [
    pytest.param("no-label", {"first_brief_at": JANUARY}, False, id="nobody-asked-for-its-links"),
    pytest.param("no-label", {}, False, id="not-started-and-nobody-asked"),
    pytest.param("unreadable", {}, True, id="issue-not-read"),
    pytest.param("unreadable", {"first_brief_at": JANUARY}, True, id="issue-not-read-after-its-start"),
])
async def test_only_a_failed_reading_counts(factory, unread, answer, values, opens):  # noqa: F811
    item = await factory.add(**values)
    factory.github.answers["/repos/Acme/App/issues/1"] = (
        unread if answer == "unreadable" else factory.github.issue(1, labels=()))
    await _polls(factory, item, 5, None)
    assert [each.status for each in await _findings(factory)] == ["open"] * opens


async def test_detail_says_until_when_and_names_ten_issues(factory, unread):  # noqa: F811
    item = await factory.add()
    factory.github.listed = {1: [factory.blocker(40)]}
    until = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=30)
    await _polls(factory, item, 5, httpx.Response(200, json={"errors": [{"type": "RATE_LIMITED"}]}, headers={
        "x-ratelimit-limit": "5000", "x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(until.timestamp()))}))
    finding, = await _findings(factory)
    assert factory.github.sent.count("/graphql") == 1 and f"until {until:%Y-%m-%d %H:%M} UTC" in finding.detail

    await operations_health_service.record_unread_links(finding.scope_id, set(range(1, 13)), None)
    finding, = await _findings(factory)
    assert "#9, #10 and 2 more" in finding.detail and "#11" not in finding.detail and "UTC" not in finding.detail
