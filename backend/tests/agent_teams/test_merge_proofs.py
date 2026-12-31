"""DP-D5b part 2: read what became of the factory's pull requests, and prove which merges a branch contains.

Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
import json
import re
from datetime import datetime, timedelta

import httpx
import pytest
import pytest_asyncio

from app.models.database import GithubRepositoryName, GithubWorkItem, TeamGithubScope
from app.services import dependency_facts as facts
from app.services import factory_audit_service as audit
from app.services.delivery_records import store_pull_outcome
from app.services.dependency_rules import evaluate
from app.services.github_app_auth_service import GithubAppUnconfigured, github_app_auth_service
from app.services.github_client import GithubClient
from app.services.issue_links_service import Blocker, IssueLinks
from tests.agent_teams.test_delivery_records import (
    CLOSED, JANUARY, MERGED, OTHER_SHA, SHA, _item, _merge, _save, _stored)
from tests.agent_teams.test_repository_identity import store  # noqa: F401 - the fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

APP, LIB = 1, 2  # GitHub's numbers of acme/app and acme/lib
HEAD, NEXT_HEAD = "e" * 40, "f" * 40
OPEN, COMPLETED = ("open", None), ("closed", "COMPLETED")
DONE, UNPROVEN, NOT_IN_BASE = (None, None), ("merge_unproven", None), ("merge_not_in_base", None)
UNREADABLE, TOO_MANY = ("merge_unproven", "unreadable"), ("merge_unproven", "too_many_requests")


def sha(number):
    return f"{number:040x}"


def blocker(number=40, state=OPEN, repository="acme/app", repository_id=APP):
    return Blocker(repository, repository_id, number, "Blocker", *state)


class GitHub:
    """GitHub, with the pull requests and the commits that a test names. It answers with its own spelling of a name."""

    def __init__(self, store):  # noqa: F811
        self.store, self.head, self.contained = store, HEAD, {}  # the merges in each head; without one: all
        self.pulls, self.numbers = {}, {"acme/app": APP, "acme/lib": LIB, "acme/lib3": 3, "acme/lib4": 4}
        self.tokens = {}  # who may read a repository; without one: everybody
        self.sent, self.credentials, self.compare_fails = [], set(), None
        self.client = GithubClient(httpx.AsyncClient(
            base_url="https://api.github.com", transport=httpx.MockTransport(self.answer)), token="own")
        self.db, self.branch = None, "main"

    async def answer(self, request):
        assert self.db is None or not self.db.in_transaction()
        path, credential = request.url.path, request.headers["authorization"].removeprefix("Bearer ")
        self.sent.append(path)
        self.credentials.add(credential)
        if path == "/graphql":  # nothing but the factory's pull requests closed an issue here
            none = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}
            numbers = re.findall(r"i(\d+): issue\(", json.loads(request.content)["query"])
            return httpx.Response(200, json={"data": {"repository": {"databaseId": APP, "nameWithOwner": "Acme/App"} | {
                f"i{number}": {"number": int(number), "closedByPullRequestsReferences": none, "timelineItems": none}
                for number in numbers}}})
        if path.startswith("/repositories/"):
            return httpx.Response(200, json={"id": int(path[14:]), "full_name": "Acme/Moved"})
        _, _, owner, name, *rest = path.split("/", 5)
        repository = f"{owner}/{name}".lower()
        if repository not in self.numbers or self.tokens.get(repository, credential) != credential:
            return httpx.Response(404)
        full_name = repository.title()
        if not rest:
            number = self.numbers[repository]
            return httpx.Response(200, json={"id": number, "full_name": full_name}) if number > 0 else httpx.Response(
                301, headers={"location": f"https://api.github.com/repositories/{-number}"})
        if rest[0] == "git":
            return httpx.Response(200, json={
                "ref": f"refs/heads/{self.branch}", "object": {"type": "commit", "sha": self.head}})
        if rest[0] == "pulls":
            answer = self.pulls[repository, int(rest[1])]
            if not isinstance(answer, dict):
                return answer
            base = {"repo": {"full_name": full_name}}
            return httpx.Response(200, json={"number": int(rest[1]), "base": base, **answer})
        if isinstance(self.compare_fails, Exception):
            raise self.compare_fails
        if self.compare_fails:
            return self.compare_fails
        merge, head = rest[1].split("...")
        inside = head not in self.contained or merge in self.contained[head]
        return httpx.Response(200, json={
            "url": f"https://api.github.com/repos/{full_name}/compare/{merge}...{head}", "base_commit": {"sha": merge},
            "merge_base_commit": {"sha": merge if inside else "0" * 40}, "status": "ahead" if inside else "diverged"})


def merged(commit=SHA):
    return {"state": "closed", "merged": True, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": commit}


CLOSED_NOW = {"state": "closed", "merged": False, "merged_at": None}
OPEN_NOW = {**CLOSED_NOW, "state": "open"}


@pytest_asyncio.fixture
async def github(store, monkeypatch):  # noqa: F811
    monkeypatch.setattr(facts, "_COMPARED", {})
    monkeypatch.setattr(facts, "_NEXT", {})
    fake = GitHub(store)
    yield fake
    await fake.client._http.aclose()


async def _known(store, conflict=False, **ages):  # noqa: F811
    """GitHub's numbers, checked that many minutes ago."""
    async with store.begin() as db:
        db.add_all(GithubRepositoryName(name=f"acme/{name}", repository_id={"app": APP, "lib": LIB}[name],
                                        conflict=conflict, checked_at=datetime.utcnow() - timedelta(minutes=age))
                   for name, age in ages.items())


async def _scope(store, number=1, **values):  # noqa: F811
    """The scope of a waiting item in acme/app."""
    item_id = await _item(store, number=number, status="pending")
    async with store.begin() as db:
        scope = await db.get(TeamGithubScope, (await db.get(GithubWorkItem, item_id)).scope_id)
        for name, value in {"base_ref": "main", **values}.items():
            setattr(scope, name, value)
        return scope.id


async def _delivered(store, numbers):  # noqa: F811
    """Each of these issues has a merged pull request with the same number and an own commit."""
    first = await _item(store, pull=numbers[0], number=numbers[0])
    async with store.begin() as db:
        one = await db.get(GithubWorkItem, first)
        for number in numbers:
            item = one if number == numbers[0] else GithubWorkItem(
                scope_id=one.scope_id, issue_number=number, issue_title="Fixture", issue_type="code", pr_number=number,
                issue_url="https://example.invalid/i", github_updated_at=JANUARY, dispatch_status="completed")
            db.add(item)
            await db.flush()
            await audit.record_merged_delivery(db, item, {"number": number, "merged_at": "2026-01-01T00:00:00Z"},
                                               source="watcher", confirmed_merge_sha=sha(number))


async def _closed(store, github, pulls):  # noqa: F811
    """Issue 40 has these pull requests, all closed without a merge."""
    async with store.begin() as db:
        for pull in pulls:
            await store_pull_outcome(db, "acme/app", 40, pull, CLOSED)
            github.pulls["acme/app", pull] = CLOSED_NOW


async def play(github, scope_id, *blockers, **options):
    """One round: read the target, prove, and judge. The result has the reason and the detail of each blocker."""
    github.sent.clear()
    async with github.store() as db:
        github.db, scope, room = db, await db.get(TeamGithubScope, scope_id), facts.RequestRoom()
        target = await facts.read_target(db, github.client, scope, room=room)
        proofs = await facts.prove(db, github.client, scope, blockers, target, room=room, **options)
        assert scope.repo_name == "App"  # the caller's objects are not expired
        github.db = None
        assert len(github.sent) == facts.ROUND_REQUESTS - room.left <= 50
        known = await facts.load_facts(db, blockers, target, proofs)
    links = IssueLinks(("acme/app", 1), "read", True, len(blockers), blockers, JANUARY)
    results = evaluate(links.issue, target, links, None, known, started=False, observed_at=JANUARY).results
    assert all(result.done is (result.reason is None) for result in results)
    return [(result.reason, result.unproven) for result in results]


def asked(github, kind):
    return [path.rsplit("/", 1)[1] for path in github.sent if f"/{kind}/" in path]


@pytest.mark.parametrize("age, number, requests, expected", [
    (59, APP, 1, APP), (0, APP, 2, APP), (61, APP, 2, APP), (None, APP, 2, APP), (None, -7, 3, 7),
], ids=["checked lately", "two numbers", "checked long ago", "not stored", "redirected"])
async def test_target_has_the_exact_head_and_the_current_number(store, github, age, number, requests, expected):  # noqa: F811
    if age is not None:
        await _known(store, conflict=age == 0, app=age)
    github.numbers["acme/app"], room = number, facts.RequestRoom()
    async with store() as db:
        scope = await db.get(TeamGithubScope, await _scope(store))
        target = await facts.read_target(db, github.client, scope, room=room)
        assert (target.repository_id, target.branch, target.head_sha) == (expected, "main", HEAD)
        assert len(github.sent) == requests == facts.ROUND_REQUESTS - room.left
        github.branch = "other"  # an answer about another branch says nothing about this one
        assert (await facts.read_target(db, github.client, scope, room=facts.RequestRoom())).head_sha is None
        github.tokens["acme/app"] = "nobody"
        target = await facts.read_target(db, github.client, scope, room=facts.RequestRoom())
        # What could not be read is not known. A number that was checked lately stays.
        assert (target.repository_id, target.head_sha) == (APP if age == 59 else None, None)
        if number < 0:  # the limit also stops the second request of a redirect
            github.tokens.clear()
            github.sent.clear()
            target = await facts.read_target(db, github.client, scope, room=facts.RequestRoom(left=1))
            assert (target.repository_id, target.head_sha, github.sent) == (None, None, ["/repos/Acme/App"])


async def test_comparison_is_for_the_exact_pair_of_commits(store, github, monkeypatch):  # noqa: F811
    await _known(store, app=0)
    await _delivered(store, [40, 41])
    scope_id, both = await _scope(store), (blocker(40), blocker(41))
    github.contained = {HEAD: {sha(40)}, NEXT_HEAD: {sha(41)}}
    assert await play(github, scope_id, *both) == [DONE, NOT_IN_BASE]
    assert len(asked(github, "compare")) == 2 and not asked(github, "pulls")
    assert await play(github, scope_id, *both) == [DONE, NOT_IN_BASE] and not asked(github, "compare")
    github.head = NEXT_HEAD  # one merge arrives, and the branch does not have the other one any more
    assert await play(github, scope_id, *both) == [NOT_IN_BASE, DONE]
    assert len(asked(github, "compare")) == 2
    facts._COMPARED.clear()  # a restart
    assert await play(github, scope_id, *both) == [NOT_IN_BASE, DONE]
    assert len(asked(github, "compare")) == 2
    monkeypatch.setattr(facts, "_MOST_COMPARED", 1)
    github.head = HEAD
    await play(github, scope_id, *both)
    assert [key[1:] for key in facts._COMPARED] == [(sha(41), HEAD)]  # the oldest ones are dropped


async def test_missing_commit_of_a_merge_is_read(store, github):  # noqa: F811
    await _merge(store, await _item(store, pull=7), 7, at=JANUARY)
    scope_id, github.pulls["acme/app", 7] = await _scope(store), merged()
    assert await play(github, scope_id, blocker()) == [DONE] and asked(github, "pulls") == ["7"]
    assert await play(github, scope_id, blocker()) == [DONE] and not asked(github, "pulls")


async def test_no_call_has_an_allowance_of_its_own(store, github):  # noqa: F811
    async with store() as db:
        scope = await db.get(TeamGithubScope, await _scope(store))
        with pytest.raises(TypeError, match="'room'"):
            await facts.read_target(db, github.client, scope)
        with pytest.raises(TypeError, match="'room'"):
            await facts.prove(db, github.client, scope, [], facts.BaseTarget("acme/app", APP, "main", HEAD))
    assert not github.sent


@pytest.mark.parametrize("number, compared", [(APP, 48), (-APP, 47)], ids=["direct", "redirected"])
async def test_moving_head_and_120_blockers_are_all_proven_in_turn(store, github, number, compared):  # noqa: F811
    github.numbers["acme/app"], numbers = number, range(100, 220)
    await _delivered(store, numbers)
    scope_id, blockers, proven = await _scope(store), [blocker(number) for number in numbers], []
    for turn in range(3):
        github.head = sha(turn + 1)
        results = await play(github, scope_id, *blockers)
        assert set(results) == {DONE, UNPROVEN}
        proven.append({number for number, result in zip(numbers, results, strict=True) if result == DONE})
        # The number, its redirect and the head of the branch count too. The first blocker without a turn is next.
        assert len(proven[-1]) == len(asked(github, "compare")) == compared and len(github.sent) == 50
        assert asked(github, "compare")[0].startswith(sha(100 + turn * compared))
    assert set.union(*proven) == set(numbers)


@pytest.mark.parametrize("closed_before", [True, False], ids=["stored close", "no outcome"])
@pytest.mark.parametrize("answer, expected, stored", [
    (CLOSED_NOW, DONE, ["closed_unmerged"]), (OPEN_NOW, UNPROVEN, []), (merged(), DONE, ["merged"]),
    (merged(OTHER_SHA), NOT_IN_BASE, ["merged"]), (httpx.Response(500), UNREADABLE, []),
    (httpx.Response(404), UNREADABLE, []),
], ids=["closed", "reopened", "merged", "merged elsewhere", "server error", "not visible"])
async def test_outcome_is_read_in_the_same_round(  # noqa: PLR0913
        store, github, closed_before, answer, expected, stored):  # noqa: F811
    await _known(store, app=0)
    await _item(store, pull=7)
    if closed_before:
        await _save(store, 7, CLOSED)
    scope_id, done = await _scope(store), blocker(state=COMPLETED)
    github.pulls["acme/app", 7], github.contained = answer, {HEAD: {SHA}}
    before = ["closed_unmerged"] if closed_before else []
    assert await play(github, scope_id, done, store=False) == [expected]
    assert [each.after_values["outcome"] for each in await _stored(store)] == before
    assert await play(github, scope_id, done) == [expected] and asked(github, "pulls") == ["7"]
    assert {each.after_values["outcome"] for each in await _stored(store)} == {*before, *stored}
    async with store() as db:
        scope = await db.get(TeamGithubScope, scope_id)
        target = await facts.read_target(db, github.client, scope, room=facts.RequestRoom())
        later = (await facts.load_facts(db, [done], target))["acme/app", 40]
    # Another round knows a stored merge. A close must be read again each time.
    assert later.unresolved_pulls == (frozenset() if stored == ["merged"] else {7})
    await play(github, scope_id, done)
    assert asked(github, "pulls") == ([] if stored == ["merged"] else ["7"])


@pytest.mark.parametrize("other, expected", [
    (MERGED, DONE), (facts.PullOutcome("merged", OTHER_SHA, JANUARY), UNPROVEN),
], ids=["the same merge", "another commit"])
async def test_another_session_stores_the_first_outcome(store, github, monkeypatch, other, expected):  # noqa: F811
    await _item(store, pull=7)
    scope_id, find = await _scope(store), audit.find_by_operation

    async def lose_the_race(db, key):
        found = await find(db, key)
        monkeypatch.setattr(audit, "find_by_operation", find)
        await _save(store, 7, other)
        return found

    github.pulls["acme/app", 7] = merged()
    monkeypatch.setattr(audit, "find_by_operation", lose_the_race)
    assert await play(github, scope_id, blocker()) == [expected]
    assert [each.after_values["merge_commit_sha"] for each in await _stored(store)] == [other.merge_commit_sha]


async def test_only_the_credential_of_the_waiting_scope_is_used(store, github, monkeypatch):  # noqa: F811
    async def mint(installation, *_, **__):
        if installation == 9:
            raise GithubAppUnconfigured()
        return f"app-{installation}"

    monkeypatch.setattr(github_app_auth_service, "mint_repository_token", mint)
    await _delivered(store, [41])
    # These need all kinds of requests: the branch, two repositories, a pull request and a comparison.
    both = blocker(41), blocker(repository="acme/lib", repository_id=None)
    await _item(store, pull=7, repository="Acme/Lib")
    github.pulls["acme/lib", 7], github.tokens["acme/lib"] = merged(), "app-5"
    own, waiting, reader, broken = [await _scope(store, number, **values) for number, values in enumerate((
        {}, *({"github_auth_mode": "app", "github_app_installation_id": each} for each in (4, 5, 9))), 1)]
    for scope_id, name in (own, "own"), (waiting, "app-4"), (broken, None), (reader, "app-5"):
        facts._COMPARED.clear()
        github.credentials.clear()
        read = [UNREADABLE if name is None else DONE, DONE if name == "app-5" else UNREADABLE]
        assert await play(github, scope_id, *both) == read and github.credentials == {name} - {None}
    # The merge is stored now, so the other teams need no reading of the pull request.
    await _known(store, lib=0)
    assert await play(github, waiting, *both) == [DONE] * 2 and not asked(github, "pulls")


async def test_a_repository_without_a_number_is_looked_up_within_the_limit(store, github):  # noqa: F811
    libraries, numbers, unknown = ("lib", "lib3", "lib4"), range(100, 150), ("repository_unresolved", None)
    await _known(store, app=0)
    for name in libraries:
        await _merge(store, await _item(store, pull=7, repository=f"Acme/{name}"), 7, at=JANUARY)
    await _delivered(store, numbers)
    marks = [blocker(repository=f"acme/{name}", repository_id=None) for name in libraries]
    scope_id, others = await _scope(store), [blocker(number) for number in numbers]
    assert await play(github, scope_id, *others, *marks) == [DONE] * 49 + [UNPROVEN] + [unknown] * 3
    # The next round starts with the last one of these. Three lookups leave room for 45 of the others.
    github.head = NEXT_HEAD
    assert await play(github, scope_id, *others, *marks) == [DONE] * 45 + [UNPROVEN] * 4 + [DONE] * 4
    assert len(github.sent) == 50 and [path for path in github.sent if path.count("/") == 3] == [
        f"/repos/acme/{name}" for name in libraries]
    github.tokens["acme/lib"] = "nobody"
    assert await play(github, scope_id, marks[0]) == [("repository_unresolved", "unreadable")]
    await _known(store, lib=0)  # GitHub gave the number lately
    assert await play(github, scope_id, marks[0]) == [DONE] and len(github.sent) == 1


async def test_blocker_that_needs_more_than_a_round_does_not_stop_the_others(store, github):  # noqa: F811
    await _known(store, app=0)
    await _closed(store, github, range(1, 61))
    await _delivered(store, range(100, 130))
    scope_id = await _scope(store)
    blockers = [blocker(40, COMPLETED), *(blocker(number) for number in range(100, 130))]
    # A blocker that is done without a request comes before it, and does not count as asked.
    done = blocker(39, COMPLETED, "acme/lib", LIB)
    assert await play(github, scope_id, *blockers, done) == [TOO_MANY] + [UNPROVEN] * 30 + [DONE]
    # It was the only one asked and did not finish, so the next one starts. What one round read is not kept for it.
    assert await play(github, scope_id, *blockers) == [UNPROVEN] + [DONE] * 30
    assert asked(github, "compare")[0] == f"{sha(100)}...{HEAD}" and len(asked(github, "pulls")) == 19
    assert await play(github, scope_id, *blockers) == [TOO_MANY] + [DONE] * 30


async def test_blocker_that_was_cut_off_starts_the_next_round(store, github):  # noqa: F811
    await _known(store, app=0)
    await _delivered(store, range(10, 40))
    await _closed(store, github, range(201, 241))
    await _delivered(store, range(50, 70))
    scope_id = await _scope(store)
    blockers = [*(blocker(number) for number in range(10, 40)), blocker(40, COMPLETED), blocker(50)]
    assert await play(github, scope_id, *blockers) == [DONE] * 30 + [UNPROVEN] * 2
    assert await play(github, scope_id, *blockers) == [DONE] * 32
    assert github.sent[1:41] == [f"/repos/acme/app/pulls/{pull}" for pull in range(201, 241)]


@pytest.mark.parametrize("failure, second", [("rate limit", 100), ("network", 101)])
async def test_failure_of_github_ends_the_round(store, github, failure, second):  # noqa: F811
    await _known(store, app=0)
    await _delivered(store, [100, 101, 102])
    scope_id, blockers = await _scope(store), [blocker(number) for number in (100, 101, 102)]
    github.compare_fails = {"rate limit": httpx.Response(429), "network": httpx.ConnectError("fixture")}[failure]
    results = await play(github, scope_id, *blockers)
    assert len(github.sent) == 2 and set(results[1:]) == {UNPROVEN}
    # A refused request says nothing about its blocker, so that one keeps its turn.
    assert results[0] == (UNREADABLE if failure == "network" else UNPROVEN)
    assert facts._NEXT == {scope_id: ("acme/app", second)}


async def test_blockers_that_no_reading_can_release_cost_no_request(store, github):  # noqa: F811
    await _known(store, app=0)
    await _item(store, pull=7, status="in_progress")
    await _delivered(store, [41, 42])
    cancelled, reopened = blocker(41, ("closed", "NOT_PLANNED")), blocker(42, ("open", "REOPENED"))
    others = blocker(43), blocker(44, COMPLETED, "acme/lib", LIB)
    results = await play(github, await _scope(store), blocker(), cancelled, reopened, *others)
    assert [reason for reason, _ in results] == ["blocked", "blocker_cancelled", "blocker_reopened", "blocked", None]
    assert len(github.sent) == 1  # only the head of the branch
