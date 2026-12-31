"""#3220: a blocker that another factory or a person delivered must have its merge in the start branch.

Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
import json
import re
from dataclasses import replace

import httpx
import pytest
import pytest_asyncio

from app.models.database import TeamGithubScope
from app.services import dependency_facts as facts
from app.services.closing_evidence import closes
from app.services.dependency_rules import BaseTarget, BlockerFacts, judge
from tests.agent_teams.test_merge_proofs import APP, COMPLETED, HEAD, LIB, OPEN, GitHub, _scope, blocker, sha
from tests.agent_teams.test_repository_identity import store  # noqa: F401 - the fixture

A, B = sha(1), sha(2)
DONE, UNREADABLE = (None, None), ("merge_unproven", "unreadable")
NOT_IN_BASE = ("merge_not_in_base", None)
BEFORE, REOPENED_AT, AFTER = "2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z", "2026-03-01T00:00:00Z"


def pull(commit=A, body="Closes #40", at=BEFORE, repository=APP, merged=True):
    return {"__typename": "PullRequest", "number": 7, "merged": merged, "mergedAt": at if merged else None,
            "body": body, "mergeCommit": {"oid": commit}, "repository": {"databaseId": repository}}


def mention(found):
    return {"__typename": "CrossReferencedEvent", "source": found}


def reopened(at=REOPENED_AT):
    return {"__typename": "ReopenedEvent", "createdAt": at}


def closed(closer=None):
    return {"__typename": "ClosedEvent", "closer": closer}


class Deliveries(GitHub):
    """The fake GitHub of the merge proofs, with what closed each issue and which pull requests name it."""

    def __init__(self, store):  # noqa: F811
        super().__init__(store)
        self.events, self.closing, self.queries = {}, {}, []  # events: the pages of each issue
        self.broken, self.more_closing = set(), False

    async def answer(self, request):
        if request.url.path != "/graphql":
            return await super().answer(request)
        body = json.loads(request.content)
        numbers = [int(number) for number in re.findall(r"i(\d+): issue\(", body["query"])]
        page = int(body["variables"]["c"] or 0)
        self.queries.append((numbers, page))
        if self.broken & {*numbers, *((number, page) for number in numbers)}:
            return httpx.Response(200, json={"errors": [{"message": "private text"}]})
        answer = {"databaseId": APP, "nameWithOwner": "Acme/App"}
        for number in numbers:
            pages = self.events.get(number, [[]])
            answer[f"i{number}"] = {
                "number": number,
                "closedByPullRequestsReferences": {
                    "pageInfo": {"hasNextPage": self.more_closing}, "nodes": self.closing.get(number, [])},
                "timelineItems": {
                    "pageInfo": {"hasNextPage": page + 1 < len(pages), "endCursor": str(page + 1)},
                    "nodes": pages[page]}}
        return httpx.Response(200, json={"data": {"repository": answer}})


@pytest_asyncio.fixture
async def github(store, monkeypatch):  # noqa: F811
    monkeypatch.setattr(facts, "_COMPARED", {})
    monkeypatch.setattr(facts, "_NEXT", {})
    fake = Deliveries(store)
    yield fake
    await fake.client._http.aclose()


@pytest_asyncio.fixture
async def judged(store, github):  # noqa: F811
    """One round for blockers of acme/app: the reason and what could not be read, for each."""
    scope_id = await _scope(store)

    async def run(*blockers, room=None):
        blockers = blockers or (blocker(40, COMPLETED),)
        async with store() as db:
            scope = await db.get(TeamGithubScope, scope_id)
            target = await facts.read_target(db, github.client, scope, room=facts.RequestRoom())
            proofs = await facts.prove(db, github.client, scope, blockers, target,
                                       room=room or facts.RequestRoom(), turns={})
            found = await facts.load_facts(db, blockers, target, proofs)
        results = []
        for each in blockers:
            known = found[each.repository, each.number]
            _, reason, _ = judge(each, known, target)
            results.append((reason, known.unproven if reason else None))
        return results

    return run


@pytest.mark.asyncio
async def test_a_merge_into_the_start_branch_is_done(github, judged):
    github.events[40] = [[mention(pull())]]
    assert await judged() == [DONE]


@pytest.mark.asyncio
async def test_a_merge_into_another_branch_holds_the_item(github, judged):
    github.events[40], github.contained = [[mention(pull())]], {HEAD: set()}
    assert await judged() == [NOT_IN_BASE]


@pytest.mark.asyncio
@pytest.mark.parametrize("events, closing", [
    pytest.param([closed()], [], id="closed-by-hand"),
    pytest.param([mention(pull(body="See #40"))], [], id="mention-only"),
    pytest.param([mention(pull(body="```\nCloses #40\n```"))], [], id="word-in-a-code-block"),
    pytest.param([mention(pull(repository=LIB))], [], id="another-repository"),
    pytest.param([mention(pull(merged=False))], [], id="not-merged"),
    pytest.param([mention(pull()), reopened()], [pull()], id="merged-before-a-reopening"),
    pytest.param([mention({"__typename": "Issue"}), closed({"__typename": "Commit"})], [], id="no-pull-request"),
])
async def test_what_does_not_count_leaves_the_issue_done(github, judged, events, closing):
    github.events[40], github.closing[40], github.contained = [events], closing, {HEAD: set()}
    assert await judged() == [DONE]


@pytest.mark.asyncio
@pytest.mark.parametrize("events, closing, inside", [
    pytest.param([], [pull(body="")], set(), id="closing-link"),
    pytest.param([closed(pull(body=""))], [], set(), id="closer"),
    pytest.param([mention(pull(body="Fixes Acme/App#40"))], [], set(), id="full-name"),
    # The first merge is in the branch, but it is older than the reopening.
    pytest.param([mention(pull()), reopened(), mention(pull(B, at=AFTER))], [], {A}, id="merged-after-a-reopening"),
])
async def test_what_counts_holds_outside_the_start_branch(github, judged, events, closing, inside):
    github.events[40], github.closing[40], github.contained = [events], closing, {HEAD: inside}
    assert await judged() == [NOT_IN_BASE]


@pytest.mark.asyncio
@pytest.mark.parametrize("inside, result", [({B}, DONE), (set(), NOT_IN_BASE)], ids=["one-is-in", "none-is-in"])
async def test_one_of_two_merges_in_the_branch_is_enough(github, judged, inside, result):
    github.events[40], github.contained = [[mention(pull(A, at=AFTER)), mention(pull(B))]], {HEAD: inside}
    assert await judged() == [result]


@pytest.mark.asyncio
async def test_the_events_are_read_to_their_end(github, judged):
    github.events[40], github.contained = [[closed()], [mention(pull())]], {HEAD: set()}
    assert await judged() == [NOT_IN_BASE]
    assert github.queries == [([40], 0), ([40], 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize("break_it", [
    pytest.param(lambda github: github.broken.add(40), id="first-page"),
    pytest.param(lambda github: github.broken.add((40, 1)), id="further-page"),
    pytest.param(lambda github: setattr(github, "more_closing", True), id="closing-links-cut-off"),
    pytest.param(lambda github: github.events.update({40: [[mention(None)]]}), id="hidden-pull-request"),
    pytest.param(lambda github: github.events.update({40: [[mention(pull(commit=None))]]}), id="no-commit"),
    pytest.param(lambda github: setattr(github, "compare_fails", httpx.Response(500)), id="comparison"),
])
async def test_what_cannot_be_read_is_never_done(github, judged, caplog, break_it):
    github.events[40] = [[mention(pull())], []]
    break_it(github)
    assert await judged() == [UNREADABLE] and "private text" not in caplog.text


@pytest.mark.asyncio
async def test_one_unreadable_issue_does_not_hold_the_others(github, judged):
    github.broken.add(41)
    assert await judged(blocker(40, COMPLETED), blocker(41, COMPLETED)) == [DONE, UNREADABLE]


@pytest.mark.asyncio
async def test_one_request_reads_twenty_blockers_and_the_limit_stays(github, judged):
    blockers = [blocker(number, COMPLETED) for number in range(100, 145)]
    results = await judged(*blockers, room=facts.RequestRoom(2))
    assert [len(numbers) for numbers, _ in github.queries] == [20, 20]
    assert results == [DONE] * 40 + [("merge_unproven", None)] * 5


@pytest.mark.asyncio
async def test_a_blocker_of_another_repository_or_an_open_one_is_not_read(github, judged):
    assert await judged(blocker(40, COMPLETED, "acme/lib", LIB), blocker(41, OPEN)) == [DONE, ("blocked", None)]
    assert not github.queries


@pytest.mark.parametrize("state, known", [
    pytest.param(OPEN, {}, id="open"),
    pytest.param(("closed", "NOT_PLANNED"), {}, id="cancelled"),
    pytest.param(COMPLETED, {"unfinished": True}, id="unfinished"),
    pytest.param(COMPLETED, {"unresolved_pulls": frozenset({7})}, id="open-proof"),
    pytest.param(COMPLETED, {"repository_unresolved": True}, id="unresolved-repository"),
])
def test_the_check_releases_nothing_that_was_held(state, known):
    records = BlockerFacts(**{
        "unfinished": False, "delivery": "none", "merge_commit_sha": None, "unresolved_pulls": frozenset(),
        "contained": None, "repository_unresolved": False, "closing": ((A, True),), **known})
    target = BaseTarget("acme/app", APP, "main", HEAD)
    _, reason, _ = judge(blocker(40, state), records, target)
    assert reason is not None
    assert reason == judge(blocker(40, state), replace(records, closing=()), target)[1]


@pytest.mark.parametrize("body, counts", [
    ("Closes #40", True), ("closed: #40.", True), ("RESOLVES Acme/App#40", True), ("This fixes\t#40", True),
    ('The old text said "Closes #40"', True), ("<!--\n```\n-->\nCloses #40", True),
    ("```\n<!--\n```\nCloses #40", True), ("Use `<!--`.\r\n\r\nCloses #40", True),
    ("```x``` is new\nCloses #40", True),
    ("See #40", False), ("Closes #400", False), ("Closes other/lib#40", False), ("hotfix #40", False),
    ("Closes the gap of #40", False), ("Closes `x` #40", False), ("`Closes #40`", False),
    ("Run ``git log\nCloses #40``", False), ("~~~\nCloses #40\n~~~", False), ("```sh\nCloses #40", False),
    ("> Closes #40", False), ("> said\nCloses #40", False), ("<!-- Closes #40 -->", False),
    ("Text\n\n    Closes #40", False), ("<pre>\nCloses #40\n</pre>", False),
])
def test_only_a_closing_word_in_plain_text_counts(body, counts):
    assert closes(body, "Acme/App", 40) is counts
