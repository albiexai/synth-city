"""#2692 (DP-D6a): the reading job stores the "blocked by" links of the campaign's issues, for display only.

The real GitHub client reads a fake transport. The order of two readings and two writers at once are also tested on
PostgreSQL: set SYNTH_CITY_TEST_POSTGRES_URL to an isolated database.
"""
import asyncio
import json
from datetime import datetime, timedelta

import httpx
import pytest

from app.config import Settings
from app.models.database import GithubWorkItem
from app.services import campaign_reading_job as job_module
from app.services.github_offline import OfflineCampaignClient
from app.services.issue_links_service import Blocker, IssueLinks, load_links, store_links
from tests.agent_teams.test_campaign_reading import (  # noqa: F401  (two fixtures)
    T1, Github, _issue, database, team, two_sessions,
)
from tests.agent_teams.test_campaign_reading_budget import now  # noqa: F401  (a fixture)
from tests.agent_teams.test_campaign_reading_job import MINUTE, job, poll, sessions, stored, switch  # noqa: F401
from tests.agent_teams.test_issue_links import FakeGraphql, answer, node

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

READ_AT = datetime(2026, 1, 1, 12)


def linked(number, total=1, **extra):
    return _issue(number, issue_dependencies_summary={"total_blocked_by": total}, **extra)


class Api:
    """The REST reading of ``Github`` and the links of ``FakeGraphql``, with GraphQL's quota when a test sets it."""

    def __init__(self, *issues):
        self.rest, self.links, self.remaining = Github(issues), FakeGraphql(), None
        self.links.issues = {issue["number"]: answer(issue["number"], node(90)) for issue in issues}

    @property
    def asked(self):
        """The issue numbers of each link request since the last look."""
        asked, self.links.asked = self.links.asked, []
        return asked

    def __call__(self, request):
        if request.url.path == "/repos/o/r":  # for a decision, which test_dependency_display.py tests
            return httpx.Response(502)
        if request.url.path != "/graphql":
            return self.rest(request)
        response = self.links(request)
        if self.remaining is not None:
            response.headers.update({"x-ratelimit-limit": "5000", "x-ratelimit-remaining": str(self.remaining),
                                     "x-ratelimit-reset": str(int((T1 + timedelta(hours=1)).timestamp()))})
        return response


async def links_of(sessions, *numbers):  # noqa: F811
    async with sessions() as db:
        return await load_links(db, "O/R", numbers)


async def work_item(db, scope, number, status="pending", **values):
    db.add(GithubWorkItem(scope_id=scope.id, issue_number=number, issue_title=f"Issue {number}", issue_url="fixture",
                          github_updated_at=READ_AT, dispatch_status=status, **values))
    await db.commit()


async def test_unlabelled_and_closed_issues_get_links(sessions, now):  # noqa: F811
    async with sessions() as db:
        await team(db, selector="milestone:v4.7")
    api = Api(linked(2), linked(3, state="closed", state_reason="completed"), linked(4, total=0), linked(5, total=None))

    async def handler(request):
        assert sessions.open == 0 or request.url.path == "/repos/o/r"  # no transaction is open during a request
        now[0] = T1 + MINUTE  # the campaign reading takes a minute
        return api(request)

    await poll(job(now), handler, sessions)

    assert api.asked == [[2, 3, 5]]  # GitHub already said that 4 has none; for 5 it said nothing
    found = await links_of(sessions, 2, 3, 4, 5)
    assert {number: (links.links.status, links.links.complete, links.links.total, len(links.links.blockers))
            for number, links in found.items()} == {
        2: ("read", True, 1, 1), 3: ("read", True, 1, 1), 4: ("read", True, 0, 0), 5: ("read", True, 1, 1)}
    assert found[2].links.blockers == (Blocker("o/r", 7, 90, "issue 90", "open", None),)
    # "No links" is as old as the campaign reading that said so.
    assert found[2].links.read_at - found[4].links.read_at == MINUTE


async def test_the_newer_of_two_campaign_readings_counts(sessions, now):  # noqa: F811
    async with sessions() as db:
        await team(db, selector="milestone:v4.7")
    api, reader = Api(linked(2)), job(now)
    await poll(reader, api, sessions)

    async with sessions() as db:
        await team(db, selector="label:delivery", name="second")
    api.rest.issues[0] = linked(2, total=0, labels=[{"name": "delivery"}])
    now[0] = T1 + MINUTE / 2  # only the second team is due
    await poll(reader, api, sessions)

    assert (await links_of(sessions, 2))[2].links.total == 0


@pytest.mark.parametrize("failure", ["refused", "raised"])
async def test_link_failure_keeps_the_count(sessions, now, monkeypatch, failure):  # noqa: F811
    async with sessions() as db:
        _, scope, _ = await team(db, selector="milestone:v4.7")
    api, reader = Api(linked(2)), job(now)
    await poll(reader, api, sessions)
    [before] = (await links_of(sessions, 2)).values()

    now[0] = T1 + 10 * MINUTE
    api.rest.issues.append(linked(3))
    if failure == "refused":
        api.links.fail = lambda numbers: httpx.Response(502)
    else:
        async def broken(*args):
            raise RuntimeError("private text")

        monkeypatch.setattr(job_module, "read_links", broken)
    await poll(reader, api, sessions)

    assert await stored(sessions, scope.id) == [2, 3]
    found = await links_of(sessions, 2, 3)
    # The old blocker stays for display, but nobody can take the links for complete.
    assert (found[2].links.status, found[2].links.complete, found[2].links.blockers, found[2].links.read_at) == (
        "unread", False, before.links.blockers, before.links.read_at)
    assert (found[3].links.status, found[3].links.complete, found[3].links.read_at) == ("unread", False, None)
    assert api.asked  # it was tried, and is not tried again each minute
    now[0] += 2 * MINUTE
    await poll(reader, api, sessions)
    assert api.asked == []


async def test_unchanged_issues_are_not_read_each_minute(sessions, now):  # noqa: F811
    async with sessions() as db:
        await team(db, selector="milestone:v4.7")
    api, reader = Api(linked(2), linked(3), linked(4)), job(now)
    await poll(reader, api, sessions)
    assert api.asked == [[2, 3, 4]]

    now[0] = T1 + 2 * MINUTE
    await poll(reader, api, sessions)
    assert api.asked == []

    # GitHub's list and the links can name different totals for ever: only a change in the list counts.
    api.rest.issues[0], api.rest.issues[1] = linked(2, total=5), linked(3, state="closed")
    now[0] = T1 + 4 * MINUTE
    await poll(reader, api, sessions)
    assert api.asked == [[2, 3]]
    now[0] = T1 + 6 * MINUTE
    await poll(reader, api, sessions)
    assert api.asked == []

    now[0] = T1 + 10 * MINUTE
    await poll(reader, api, sessions)
    assert api.asked == [[4]]


async def test_a_change_during_a_restart_is_read_within_ten_minutes(sessions, now):  # noqa: F811
    async with sessions() as db:
        await team(db, selector="milestone:v4.7")
    api = Api(linked(2))
    await poll(job(now), api, sessions)
    api.asked  # noqa: B018  (forget the first request)

    api.rest.issues[0] = linked(2, total=0)
    reader = job(now)  # a new controller
    now[0] = T1 + 2 * MINUTE
    await poll(reader, api, sessions)
    now[0] = T1 + 11 * MINUTE
    await poll(reader, api, sessions)

    [found] = (await links_of(sessions, 2)).values()
    assert (found.links.total, found.links.blockers, api.asked) == (0, (), [])


@pytest.mark.parametrize("remaining,reads", [(500, False), (501, True)], ids=["a tenth is left", "more than a tenth"])
async def test_low_graphql_quota_is_left_to_the_poll(sessions, now, remaining, reads):  # noqa: F811
    async with sessions() as db:
        _, scope, _ = await team(db, selector="milestone:v4.7")
    api, reader = Api(linked(2)), job(now)
    api.remaining = remaining
    await poll(reader, api, sessions)
    assert api.asked == [[2]]  # no quota is known yet

    api.rest.issues += [linked(3), linked(4, total=0)]
    now[0] = T1 + 2 * MINUTE
    await poll(reader, api, sessions)

    assert api.asked == ([[3]] if reads else [])
    assert await stored(sessions, scope.id) == [2, 3, 4]  # the count has its own quota
    assert set(await links_of(sessions, 3, 4)) == ({3, 4} if reads else {4})
    now[0] = T1 + timedelta(hours=1)
    await poll(reader, api, sessions)
    assert api.asked == [[2, 3] if reads else [3, 2]]  # what waited comes first


async def test_a_rate_limit_is_no_failure_of_an_issue(sessions, now):  # noqa: F811
    async with sessions() as db:
        await team(db, selector="milestone:v4.7")
    api, reader = Api(linked(2)), job(now)
    api.links.fail = lambda numbers: httpx.Response(429, headers={"retry-after": "60"})
    await poll(reader, api, sessions)
    assert (api.asked, await links_of(sessions, 2)) == ([[2]], {})

    api.links.fail = lambda numbers: None
    now[0] = T1 + 2 * MINUTE
    await poll(reader, api, sessions)

    assert (await links_of(sessions, 2))[2].links.status == "read"


async def test_the_reserve_holds_while_a_bad_issue_is_searched(sessions, now):  # noqa: F811
    async with sessions() as db:
        await team(db, selector="milestone:v4.7")
    api = Api(*(linked(number) for number in range(1, 9)))

    def fail(numbers):
        api.remaining = 503 - 3 * (len(api.links.asked) - 1)  # each request costs three
        return httpx.Response(502)

    api.links.fail = fail
    await poll(job(now), api, sessions)

    assert api.remaining == 500 and len(api.asked) == 2
    found = await links_of(sessions, *range(1, 9))  # their request failed, so they are not known any more
    assert [found[number].links.status for number in range(1, 9)] == ["unread"] * 8


@pytest.mark.parametrize("remaining", [501, 500, 499])
async def test_a_failure_counts_also_when_it_uses_up_the_quota(sessions, now, remaining):  # noqa: F811
    async with sessions() as db:
        await team(db, selector="milestone:v4.7")
    api, reader = Api(linked(2, total=0), linked(3)), job(now)
    await poll(reader, api, sessions)

    api.rest.issues = [linked(2), linked(3, total=2), linked(4)]
    api.remaining = remaining  # what is left after the answer, which has no issue 2 and no issue 4
    api.links.fail = lambda numbers: httpx.Response(200, json={"data": {"repository": {
        "i2": None, "i3": answer(3, node(90), node(91)), "i4": None}}})
    now[0] = T1 + 2 * MINUTE
    await poll(reader, api, sessions)

    found = await links_of(sessions, 2, 3, 4)
    at = now[0].replace(tzinfo=None)
    assert {number: (links.links.status, links.links.complete, links.links.read_at, links.attempted_at)
            for number, links in found.items()} == {
        2: ("unread", False, T1.replace(tzinfo=None), at), 3: ("read", True, at, at), 4: ("unread", False, None, at)}


async def test_one_round_asks_one_batch(sessions, now):  # noqa: F811
    async with sessions() as db:
        await team(db, selector="milestone:v4.7")
    api, reader = Api(*(linked(number) for number in range(1, 151))), job(now)

    await poll(reader, api, sessions)
    assert api.asked == [list(range(1, 101))]
    await poll(reader, api, sessions)

    assert api.asked == [list(range(101, 151))]
    assert reader.requests_in_the_last_hour() == len(api.rest.paths)  # link requests leave the budget of the count


async def test_disabled_scope_is_read(sessions, now):  # noqa: F811
    async with sessions() as db:
        _, scope, _ = await team(db, selector="milestone:v4.7")
        await work_item(db, scope, 8)  # an item outside of the campaign
    await switch(sessions, scope, enabled=False, autonomy_enabled=False)
    api = Api(linked(2))

    await poll(job(now), api, sessions)

    assert api.asked == [[2, 8]]


@pytest.mark.parametrize("automated", [True, False])
async def test_unfinished_items_of_a_team_without_a_campaign_get_links(sessions, now, automated):  # noqa: F811
    async with sessions() as db:
        _, scope, _ = await team(db, milestone=None)  # it selects nothing, so it has no reading
        await work_item(db, scope, 5)
        await work_item(db, scope, 6, "merged")
        await work_item(db, scope, 7, milestone_replaced_at=READ_AT)
    await switch(sessions, scope, enabled=True, autonomy_enabled=automated)
    api = Api()

    await poll(job(now), api, sessions)

    assert api.asked == ([[5]] if automated else [])
    assert api.rest.paths == []


async def test_older_reading_does_not_replace_a_newer_one(two_sessions):  # noqa: F811
    def reading(status, *blockers):
        found = tuple(Blocker("o/r", None, number, "a title", "closed", "COMPLETED") for number in blockers)
        return [IssueLinks(("o/r", 2), status, status == "read", len(found), found, None)]

    seen = []
    for minutes, value in ((5, reading("read", 90)), (4, reading("read", 91)), (5, reading("unread")),
                           (6, reading("unread")), (6, reading("read", 92)), (7, reading("read", 93))):
        async with two_sessions[0]() as db:
            await store_links(db, "O/R", value, started_at=T1 + minutes * MINUTE)
        [found] = (await links_of(two_sessions[1], 2)).values()
        start = T1.replace(tzinfo=None)
        seen.append((found.links.status, [blocker.number for blocker in found.links.blockers],
                     (found.links.read_at - start) / MINUTE, (found.attempted_at - start) / MINUTE))

    assert seen == [("read", [90], 5, 5)] * 3 + [("unread", [90], 5, 6)] * 2 + [("read", [93], 7, 7)]


@pytest.mark.parametrize("two_sessions", ["postgresql"], indirect=True)  # SQLite lets only one writer in
async def test_two_writers_with_mixed_batches_do_not_deadlock(two_sessions):  # noqa: F811
    def batch(read, unread):
        return [IssueLinks(("o/r", read), "read", True, 0, (), None),
                IssueLinks(("o/r", unread), "unread", False, None, (), None)]

    arrived, both = [], asyncio.Event()

    async def write(value, minutes):
        async with two_sessions[0]() as db:
            execute = db.execute

            async def meet_after_the_first_statement(*args, **kwargs):
                result = await execute(*args, **kwargs)
                if not both.is_set():
                    arrived.append(db)
                    if len(arrived) == 2:
                        both.set()
                    await asyncio.wait_for(both.wait(), 10)
                return result

            db.execute = meet_after_the_first_statement
            await store_links(db, "O/R", value, started_at=T1 + minutes * MINUTE)

    # Each writer holds the row that it read, and then wants the row that the other one read.
    await asyncio.wait_for(asyncio.gather(write(batch(1, 2), 5), write(batch(2, 1), 6)), 20)

    found = await links_of(two_sessions[1], 1, 2)
    start = T1.replace(tzinfo=None)
    assert {number: (each.links.status, (each.attempted_at - start) / MINUTE) for number, each in found.items()} == {
        1: ("unread", 6), 2: ("read", 6)}


async def test_test_instance_reads_seeded_links(sessions, now, tmp_path):  # noqa: F811
    milestone = {"number": 7, "title": "v4.7"}
    (tmp_path / "campaign-backlog.json").write_text(json.dumps({"repositories": [
        {"owner": "o", "repo": "r", "available": True, "milestones": [milestone], "issues": [
            {"number": 1, "title": "First", "labels": [], "milestone": milestone, "blocked_by": []},
            {"number": 2, "title": "Second", "labels": [], "milestone": milestone, "blocked_by": [1]},
            {"number": 3, "title": "Third", "labels": [], "milestone": milestone, "blocked_by": [2, 99]}]}]}))
    async with sessions() as db:
        await team(db)
    client = OfflineCampaignClient.from_seed(Settings(test_instance=True, test_instance_root=str(tmp_path)))

    assert [issue["issue_dependencies_summary"]["total_blocked_by"]
            for issue in await client.list_milestone_issues("o", "r", 7)] == [0, 1, 2]
    await job_module.CampaignReadingJob(every_scope=True, clock=lambda: now[0]).poll_once(
        client=client, sessions=sessions)

    found = await links_of(sessions, 1, 2, 3)
    assert {number: (links.links.complete, links.links.total, [blocker.title for blocker in links.links.blockers])
            for number, links in found.items()} == {
        1: (True, 0, []), 2: (True, 1, ["First"]), 3: (False, 2, ["Second"])}  # the seed has no issue 99
