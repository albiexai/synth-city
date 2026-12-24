"""The "blocked by" links of issues: what was read, what is complete, and what stays unread."""
import json
import re

import httpx
import pytest
import pytest_asyncio

from app.config import settings
from app.services.github_client import GithubClient
from app.services.github_rate_limit_service import GithubRateLimitService
from app.services.issue_links_service import Blocker, blocker_from, read_links, total_blocked_by

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]


def node(number, **changes):
    return {
        "number": number, "title": f"issue {number}", "state": "OPEN", "stateReason": None,
        "repository": {"databaseId": 7, "nameWithOwner": "O/R"}, **changes,
    }


def answer(number, *nodes, summary=None, count=None, more=False):
    """One issue of the answer. Both totals are the number of nodes, unless a test says otherwise."""
    return {
        "number": number,
        "issueDependenciesSummary": {"totalBlockedBy": len(nodes) if summary is None else summary},
        "blockedBy": {"totalCount": len(nodes) if count is None else count,
                      "pageInfo": {"hasNextPage": more}, "nodes": list(nodes)},
    }


class FakeGraphql:
    """Answer each alias of a query. ``fail`` gets the numbers of a query and may return another answer."""

    def __init__(self):
        self.issues, self.asked, self.variables = {}, [], []
        self.fail = lambda numbers: None

    def __call__(self, request):
        assert request.url.path == "/graphql"
        sent = json.loads(request.content)
        aliases = re.findall(r"i(\d+): issue\(number: (\d+)\)", sent["query"])
        assert all(alias == number for alias, number in aliases)
        numbers = [int(number) for _, number in aliases]
        self.asked.append(numbers)
        self.variables.append(sent["variables"])
        failure = self.fail(numbers)
        if isinstance(failure, Exception):
            raise failure
        return failure or httpx.Response(200, json={"data": {"repository": {
            f"i{number}": self.issues.get(number, answer(number)) for number in numbers}}})


def not_found(number):
    """GitHub's real answer when one issue of a query does not exist: every other issue is in it, but so is an error."""
    return httpx.Response(200, json={"data": {"repository": {f"i{number}": None}}, "errors": [
        {"type": "NOT_FOUND", "path": ["repository", f"i{number}"], "message": "Could not resolve to an Issue"}]})


@pytest_asyncio.fixture
async def github(monkeypatch):
    api = FakeGraphql()
    monkeypatch.setattr("app.services.github_client.github_rate_limit_service", GithubRateLimitService())
    monkeypatch.setattr(settings, "github_token", "fixture-issue-links")
    async with httpx.AsyncClient(transport=httpx.MockTransport(api), base_url="https://api.github.com") as http:
        api.client = GithubClient(http=http)
        yield api


def unread(links):
    return {number for number, value in links.items() if value.status == "unread"}


@pytest.mark.parametrize("summary", [
    None, {}, {"total_blocked_by": None}, {"total_blocked_by": "0"}, {"total_blocked_by": False}, {"total_blocked_by": -1},
], ids=["no-summary", "no-total", "null", "text", "bool", "negative"])
async def test_missing_count_is_not_read_as_none(github, summary):
    total = total_blocked_by({"issue_dependencies_summary": summary})
    assert total is None
    github.issues[1] = answer(1, node(2))

    links = await read_links(github.client, "O", "R", {1: total, 3: False})

    assert github.asked == [[1, 3]]
    assert (links[1].status, links[1].complete, links[1].total) == ("read", True, 1)
    assert [blocker.number for blocker in links[1].blockers] == [2]


async def test_zero_makes_no_request(github):
    assert total_blocked_by({"issue_dependencies_summary": {"blocked_by": 3, "total_blocked_by": 0}}) == 0

    links = await read_links(github.client, "O", "R", {1: 0})

    assert github.asked == []
    assert (links[1].issue, links[1].status, links[1].complete, links[1].total, links[1].blockers) == (
        ("o/r", 1), "read", True, 0, ())
    assert links[1].read_at is not None and links[1].read_at.tzinfo is None


@pytest.mark.parametrize("failure", [
    lambda: not_found(1),
    lambda: httpx.Response(200, json={"data": {"repository": None}}),
    lambda: httpx.Response(200, json={"data": None}),
    lambda: httpx.Response(502, text="bad gateway"),
    lambda: httpx.ReadTimeout("fixture timeout"),
], ids=["errors", "no-repository", "no-data", "http-502", "timeout"])
async def test_error_answer_makes_the_batch_unread(github, failure):
    github.fail = lambda numbers: failure() if min(numbers) <= 100 else None

    links = await read_links(github.client, "O", "R", dict.fromkeys(range(1, 121), 2))

    assert unread(links) == set(range(1, 101))
    assert (links[1].complete, links[1].total, links[1].blockers, links[1].read_at) == (False, 2, (), None)
    # The second batch runs before the halves of the first one. An outage costs at most 16 extra requests.
    assert github.asked[1] == list(range(101, 121))
    assert len(github.asked) == 2 + 16


async def test_one_bad_issue_is_isolated(github):
    github.fail = lambda numbers: not_found(7) if 7 in numbers else None

    links = await read_links(github.client, "O", "R", dict.fromkeys(range(1, 101), None))

    assert unread(links) == {7}
    assert len(github.asked) <= 1 + 16


@pytest.mark.parametrize("bad", [None, answer(2, node(9)), {**answer(1), "blockedBy": None}],
                         ids=["null", "another-issue", "no-links"])
async def test_unusable_issue_is_unread(github, bad):
    github.issues = {1: bad, 5: answer(5, node(6))}

    links = await read_links(github.client, "O", "R", {1: 1, 5: 1})

    assert unread(links) == {1}
    assert links[5].complete


async def test_rate_limit_leaves_the_rest_unread(github, monkeypatch):
    limited = httpx.Response(200, headers={"x-ratelimit-remaining": "0"}, json={
        "errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]})
    github.fail = lambda numbers: limited if 101 in numbers else None
    calls, read_blocked_by = [], github.client.read_blocked_by

    async def counted(*args):
        calls.append(args)
        return await read_blocked_by(*args)

    monkeypatch.setattr(github.client, "read_blocked_by", counted)

    links = await read_links(github.client, "O", "R", dict.fromkeys(range(1, 301), 1))

    assert unread(links) == set(range(101, 301))
    assert len(calls) == 2


@pytest.mark.parametrize("issue", [
    answer(1, node(2), summary=2, count=2),
    answer(1, node(2), more=True),
    answer(1, node(2), None),
    answer(1, node(2), node(3, state="MERGED")),
    answer(1, node(2), {key: value for key, value in node(3).items() if key != "stateReason"}),
    answer(1, node(2), node(3, repository=None)),
    *(answer(1, node(2), node(3, repository={"databaseId": 7, "nameWithOwner": name}))
      for name in (" / ", "o/r\n", "o\x00/r", "o/r/x", "o", "../r", "o/..")),
    *(answer(1, node(2), node(3, repository={"databaseId": value, "nameWithOwner": "o/r"})) for value in (0, -1, True)),
    answer(1, node(2), node(2, repository={"databaseId": 7, "nameWithOwner": "o/r"})),
    answer(1, node(2), summary=2),
    answer(1, node(2), count=2),
], ids=["fewer-nodes", "next-page", "null-node", "unknown-state", "no-reason-field", "no-repository",
        "blank-name", "newline", "control", "three-parts", "one-part", "dots-owner", "dots-name", "zero-id", "negative-id",
        "bool-id", "same-blocker-twice", "higher-summary", "higher-count"])
async def test_incomplete_connection_is_not_complete(github, issue):
    github.issues[1] = issue

    links = await read_links(github.client, "O", "R", {1: 1})

    assert (links[1].status, links[1].complete) == ("read", False)
    assert {blocker.number for blocker in links[1].blockers} == {2}


async def test_closed_blocker_is_kept_with_its_reason(github):
    github.issues[1] = answer(
        1, node(2, state="CLOSED", stateReason="NOT_PLANNED"), node(3, state="CLOSED", stateReason="COMPLETED"),
        node(2, stateReason="REOPENED", repository={"databaseId": None, "nameWithOwner": "Other-1/.Repo_x"}))

    links = await read_links(github.client, "O", "R", {1: 3})

    assert links[1].complete
    assert links[1].blockers == (
        Blocker("o/r", 7, 2, "issue 2", "closed", "NOT_PLANNED"),
        Blocker("o/r", 7, 3, "issue 3", "closed", "COMPLETED"),
        Blocker("other-1/.repo_x", None, 2, "issue 2", "open", "REOPENED"),
    )


async def test_rest_and_graphql_give_the_same_blocker():
    rest = {"number": 2, "title": "issue 2", "state": "closed", "state_reason": "completed"}
    graphql = node(2, state="CLOSED", stateReason="COMPLETED")

    assert blocker_from("o/r", 7, rest) == blocker_from("O/R", 7, graphql) == Blocker(
        "o/r", 7, 2, "issue 2", "closed", "COMPLETED")


async def test_101_issues_use_two_requests(github):
    links = await read_links(github.client, "O", "R", dict.fromkeys(range(1, 102), None))

    assert [len(numbers) for numbers in github.asked] == [100, 1]
    assert github.variables == [{"o": "O", "n": "R"}] * 2
    assert len(links) == 101 and not unread(links)


@pytest.mark.parametrize("numbers", [[], [0], [-1], [True], ["1) { id } x: issue(number: 2"], list(range(1, 102))],
                         ids=["none", "zero", "negative", "bool", "text", "too-many"])
async def test_bad_numbers_never_reach_the_query(github, numbers):
    with pytest.raises(ValueError):
        await github.client.read_blocked_by("O", "R", numbers)
    assert github.asked == []


async def test_bad_number_does_not_stop_the_others(github):
    totals = {**dict.fromkeys(range(101), 1), 150: 0, -3: 0, "7": 1}

    links = await read_links(github.client, "O", "R", totals)

    assert unread(links) == {0, -3, "7"}
    assert github.asked == [list(range(1, 101))]
    assert links[150].complete
