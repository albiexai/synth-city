"""The complete ready list: every page of the list, and one confirmation for each waiting issue that it does not hold."""
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select, update

from app.models.database import GithubMilestoneWait, GithubWorkItem, GithubWorkspace
from app.services.agent_team_service import agent_team_service
from app.services.github_client import GithubClient, GithubClientResponseError
from app.services.github_dispatch_service import github_dispatch_service
from app.services.github_rate_limit_service import GithubRateLimited, GithubRateLimitService
from app.services.github_watcher_service import github_watcher_service
from app.services.ready_list_service import absent_rows, read_ready_list
from tests.agent_teams.ready_round import dispatch_ready
from tests.agent_teams.test_github_dispatch_service import (  # noqa: F401  (fixtures)
    _team, db, host_has_enough_memory, no_discovered_panes,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

READY = "albiex-synth-city-ready"
SCOPE = SimpleNamespace(id=1, repo_owner="o", repo_name="r", dispatch_label=READY)
API = "https://api.github.com/repos/o/r"


def issue(number, /, **changes):
    return {
        "number": number, "title": f"issue {number}", "state": "open", "milestone": None,
        "html_url": f"https://github.com/o/r/issues/{number}", "repository_url": API,
        "updated_at": "2026-12-01T00:00:00Z", "labels": [{"name": READY}],
        "issue_dependencies_summary": {"total_blocked_by": 0}, **changes,
    }


def without(number, field):
    return {key: value for key, value in issue(number).items() if key != field}


class FakeGithub:
    """Serve list pages and single issues. An answer that is a status code or an exception is a failure."""

    def __init__(self, *pages, issues=None, next_page=lambda page: page + 1):
        self.pages, self.issues, self.next_page = pages, issues or {}, next_page
        self.list_reads, self.confirmed = [], []

    def __call__(self, request):
        if request.url.path == "/repos/o/r/issues":
            page = int(request.url.params.get("page", 1))
            self.list_reads.append(page)
            assert len(self.list_reads) <= len(self.pages), "the reader asked for more pages than the list has"
            answer, headers = self.pages[page - 1], {}
            if page < len(self.pages):
                query = request.url.copy_set_param("page", self.next_page(page)).query.decode()
                headers["link"] = f'<{API}/issues?{query}>; rel="next"'
            return self._answer(answer, headers)
        number = int(request.url.path.removeprefix("/repos/o/r/issues/"))
        self.confirmed.append(number)
        return self._answer(self.issues.get(number, 404), {})

    @staticmethod
    def _answer(answer, headers):
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        if isinstance(answer, int):
            return httpx.Response(answer, json={"message": "failed"})
        return httpx.Response(200, json=answer, headers=headers)


async def read(github, *, absent=(), scope=SCOPE):
    async def numbers(listed):
        return absent

    async with httpx.AsyncClient(transport=httpx.MockTransport(github), base_url="https://api.github.com") as http:
        return await read_ready_list(
            GithubClient(http=http, token="fixture"), scope, absent=absent if callable(absent) else numbers)


async def test_issue_101_is_listed():
    before = datetime.utcnow()
    ready = await read(FakeGithub([issue(number) for number in range(1, 101)], [issue(101)]))
    assert set(ready.listed) == set(range(1, 102))
    assert ready.issue(101)["title"] == "issue 101"
    assert before <= ready.read_started_at <= datetime.utcnow()


async def test_the_ready_label_of_another_case_is_listed():
    """#3670: GitHub has one label for both spellings."""
    github = FakeGithub([issue(1, labels=[{"name": READY.upper()}]), issue(2, labels=[{"name": "other"}])])
    assert set((await read(github)).listed) == {1}


async def test_1200_labelled_pull_requests_do_not_hide_an_issue():
    pulls = [[issue(page * 100 + row, pull_request={}) for row in range(100)] for page in range(1, 13)]
    assert set((await read(FakeGithub(*pulls, [issue(7)]))).listed) == {7}


async def test_repeated_page_address_fails():
    github = FakeGithub([issue(1)], [issue(2)], [issue(3)], next_page=lambda page: 2)
    with pytest.raises(GithubClientResponseError, match="cycle detected"):
        await read(github)
    assert github.list_reads == [1, 2]


@pytest.mark.parametrize("second", [502, [without(2, "updated_at")], [without(2, "number")]],
                         ids=["http-error", "row-without-time", "row-without-number"])
async def test_page_two_failure_fails_the_reading(second):
    github = FakeGithub([issue(1)], second, issues={3: issue(3)})
    with pytest.raises((httpx.HTTPStatusError, GithubClientResponseError)):
        await read(github, absent=[3])
    assert github.confirmed == []


NEWER = "2026-12-02T00:00:00Z"


@pytest.mark.parametrize("first,second,listed", [
    (issue(1, title="old"), issue(1, title="new", updated_at=NEWER), {1: "new"}),
    (issue(1, title="new", updated_at=NEWER), issue(1, title="old"), {1: "new"}),
    (issue(1), issue(1, labels=[], updated_at=NEWER), {}),
    (issue(1), issue(1, state="closed", updated_at=NEWER), {}),
], ids=["newer-last", "newer-first", "label-removed", "closed"])
async def test_issue_that_moves_between_pages_is_kept_once(first, second, listed):
    ready = await read(FakeGithub([first, issue(2)], [second]))
    assert {number: row["title"] for number, row in ready.listed.items()} == {**listed, 2: "issue 2"}


async def _dispatch(session, scope, slots, status="created"):
    async def launcher(*_args):
        return SimpleNamespace(launch_id=1, items=[SimpleNamespace(status=status, error=None, tmux_target=None)])

    await dispatch_ready(session, scope, slots, launcher=launcher, labels={7: ["area:backend"]})


@pytest.mark.parametrize("state", ["marked", "held", "paused", "failed", "escalated", "milestone wait"])
async def test_every_absent_row_is_confirmed(db, state):  # noqa: F811
    preset, slots, scope = await _team(db)

    class Poll:
        async def list_ready_issues(self, *_args):
            return [issue(7, milestone={"number": 3, "title": "Later"} if state == "milestone wait" else None)]

    if state == "milestone wait":
        preset.backlog_milestone = "Now"
        await db.commit()
    await github_watcher_service.poll_scope(db, scope, Poll())
    item = await db.scalar(select(GithubWorkItem))
    if state == "marked":
        item.attention_disposition = {"kind": "waiting", "dependency_issue_number": 5, "reason": "Needs #5"}
        await db.commit()
    elif state == "held":
        await db.execute(update(GithubWorkspace).values(enabled=False))
        await _dispatch(db, scope, slots)
        assert (item.dispatch_status, item.pending_reason) == ("pending", "queued_no_workspace")
    elif state == "paused":
        await agent_team_service.set_dispatch_pause(db, preset.id, paused=True, reason="Trial")
        await _dispatch(db, scope, slots)
        assert (item.dispatch_status, item.pending_reason) == ("pending", "dispatch_paused")
    elif state == "failed":
        await _dispatch(db, scope, slots, status="failed")
        assert item.dispatch_status == "failed"
    elif state == "escalated":
        await github_dispatch_service.escalate(db, item, "owner_offline")
    else:
        assert item is None and await db.scalar(select(GithubMilestoneWait.issue_number)) == 7

    github = FakeGithub([issue(1)], issues={7: issue(7, labels=[], state="closed")})
    ready = await read(github, absent=absent_rows(db, scope), scope=scope)
    assert github.confirmed == [7] and not db.in_transaction()
    assert set(ready.listed) == {1} and ready.issue(7)["state"] == "closed"
    listed = FakeGithub([issue(7)])
    assert (await read(listed, absent=absent_rows(db, scope), scope=scope)).confirmed == {} == dict.fromkeys(listed.confirmed)


@pytest.mark.parametrize("answer", [
    without(7, "repository_url"), issue(7, repository_url="https://api.github.com/repos/o/other"),
    without(7, "number"), issue(7, number=8),
    without(7, "title"), issue(7, title=None), issue(7, title=" "),
    without(7, "state"), issue(7, state="merged"), issue(7, state=["open"]),
    without(7, "labels"), issue(7, labels=[{"id": 1}]),
    without(7, "milestone"), issue(7, milestone={"number": 3}), issue(7, milestone={"title": "Now"}),
    without(7, "updated_at"), issue(7, updated_at="soon"), issue(7, updated_at="2026-12-01T00:00:00"),
], ids=[
    "no-repository", "other-repository", "no-number", "other-number",
    "no-title", "title-without-text", "blank-title",
    "no-state", "unknown-state", "malformed-state",
    "no-labels", "label-without-name", "no-milestone", "milestone-without-title", "milestone-without-number",
    "no-time", "malformed-time", "time-without-zone",
])
async def test_malformed_confirmation_is_unreadable(answer):
    ready = await read(FakeGithub([issue(1)], issues={7: answer}), absent=[7])
    assert ready.unreadable == {7}
    assert ready.confirmed == {} and ready.issue(7) is None


async def test_one_failed_confirmation_keeps_the_others():
    failures = {5: 404, 6: 500, 7: httpx.ConnectError("offline"), 8: httpx.Response(200, content=b"not JSON")}
    ready = await read(FakeGithub([issue(1)], issues={**failures, 4: issue(4), 9: issue(9)}), absent=[9, 8, 7, 6, 5, 4])
    assert set(ready.confirmed) == {4, 9} and ready.unreadable == {5, 6, 7, 8}


async def test_rate_limit_ends_the_reading(monkeypatch):
    monkeypatch.setattr("app.services.github_client.github_rate_limit_service", GithubRateLimitService())
    limited = httpx.Response(429, headers={"retry-after": "60"}, json={"message": "slow down"})
    github = FakeGithub([issue(1)], issues={4: limited, 5: issue(5)})
    with pytest.raises(GithubRateLimited):
        await read(github, absent=[4, 5])
    assert github.confirmed == [4]


async def test_repository_name_in_another_case_is_read():
    renamed = {"html_url": "https://github.com/O/R/issues/7", "repository_url": "https://api.github.com/repos/O/R"}
    ready = await read(FakeGithub([issue(1, repository_url=renamed["repository_url"])], issues={7: issue(7, **renamed)}),
                       absent=[7])
    assert set(ready.listed) == {1} and set(ready.confirmed) == {7}
