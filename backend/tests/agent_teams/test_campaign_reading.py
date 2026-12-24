"""#2676: one reading of what a campaign selects in one repository.

The real GitHub client reads a fake transport.
"""
import httpx
import pytest

from app.services import campaign_reading_service as readings
from app.services.github_client import GithubClient
from app.services.github_rate_limit_service import GithubRateLimited


class Github:
    """One repository ``o/r`` behind the client's real URL, parsing and pagination rules."""

    def __init__(self, issues=(), *, labels=("delivery",), milestones=((7, "v4.7"),), readable=True,
                 pages=None, next_link=None):
        self.issues, self.labels, self.milestones = list(issues), labels, milestones
        self.readable, self.pages, self.next_link = readable, pages, next_link
        self.paths = []

    def __call__(self, request):
        path = request.url.path
        self.paths.append(str(request.url))
        if not self.readable:
            return httpx.Response(404)
        if path == "/repos/o/r":
            return httpx.Response(200, json={"full_name": "o/r"})
        if path.startswith("/repos/o/r/labels/"):
            name = path.rsplit("/", 1)[1]
            return httpx.Response(200, json={"name": name}) if name in self.labels else httpx.Response(404)
        if path == "/repos/o/r/milestones":
            return httpx.Response(200, json=[{"number": n, "title": t} for n, t in self.milestones])
        if path == "/repos/o/r/issues/1":
            return httpx.Response(200, json=_issue(1))
        assert path == "/repos/o/r/issues"
        if self.pages is None:
            return httpx.Response(200, json=self.issues)
        page = int(request.url.params.get("page", "1"))
        start = (page - 1) * 100 + 1
        values = [_issue(n) for n in range(start, start + 100)]
        link = self.next_link or str(request.url.copy_set_param("page", str(page + 1)))
        headers = {"Link": f'<{link}>; rel="next"'} if page < self.pages else {}
        return httpx.Response(200, json=values, headers=headers)


def _issue(number, *labels, milestone=(7, "v4.7"), **extra):
    return {"number": number, "title": f"Issue {number}", "state": "open",
            "labels": [{"name": label} for label in labels],
            "milestone": {"number": milestone[0], "title": milestone[1]},
            "html_url": f"https://github.com/o/r/issues/{number}", **extra}


def target(selector="milestone:v4.7", *, campaign_id=None, parent=None):
    return readings.ReadingTarget(1, campaign_id, "o", "r", selector, parent)


async def fetch(github, value):
    async with httpx.AsyncClient(transport=httpx.MockTransport(github), base_url="https://api.github.com") as http:
        return await readings.fetch_selected(GithubClient(http=http, token="fixture"), value)


async def read(github, value):
    return readings.select_issues(await fetch(github, value), value)


@pytest.mark.asyncio
async def test_one_answer_is_filtered_for_each_scope():
    one = target(parent=("o/r", 1))
    two = target("milestone:v4.7 -label:later", campaign_id=5, parent=("o/r", 2))
    raw = await fetch(Github([_issue(1), _issue(2), _issue(3, "later"), _issue(4, pull_request={})]), one)

    assert [issue.number for issue in readings.select_issues(raw, one).issues] == [2, 3]
    assert [issue.number for issue in readings.select_issues(raw, two).issues] == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("parent,outcome,numbers,requests", [
    (("o/r", 1), "complete", [2], 2),
    (("other/repo", 1), "failed", None, 0),  # o/r#1 is another issue than other/repo#1
    (None, "failed", None, 0),
])
async def test_team_with_only_a_parent_issue_reads_the_parent_milestone(parent, outcome, numbers, requests):
    github = Github([_issue(1), _issue(2)])

    result = await read(github, target("", parent=parent))

    assert result.outcome == outcome
    assert (result.issues and [issue.number for issue in result.issues]) == numbers
    assert len(github.paths) == requests


@pytest.mark.asyncio
async def test_backlog_milestone_title_is_not_campaign_syntax():
    title = "Release -label:later"
    github = Github([_issue(2, "later", milestone=(8, title))], milestones=((8, title),))

    result = await read(github, target(f"milestone:{title}"))

    assert (result.outcome, [issue.number for issue in result.issues]) == ("complete", [2])


@pytest.mark.asyncio
@pytest.mark.parametrize("milestones,expected", [
    (((7, "v4.6"),), ("not_found", "milestone 'v4.7'")),
    (((7, "v4.7"), (8, "v4.7")), ("failed", None)),
])
async def test_missing_milestone_is_named(milestones, expected):
    result = await read(Github(milestones=milestones), target())

    assert (result.outcome, result.missing) == expected
    assert result.issues is None


@pytest.mark.asyncio
@pytest.mark.parametrize("existing,outcome,missing", [
    ("delivery", "complete", None),
    ("shipping", "not_found", "label 'delivery'"),
])
async def test_renamed_label_is_not_an_empty_campaign(existing, outcome, missing):
    github = Github([_issue(2, "delivery", "area:x", state="closed", state_reason="completed")], labels=(existing,))

    result = await read(github, target("label:delivery", campaign_id=5))

    assert (result.outcome, result.missing) == (outcome, missing)
    assert result.issues == (None if missing else (
        readings.StoredIssue(2, "Issue 2", "closed", "completed", ("area:x", "delivery"), "v4.7", None),))
    assert any(url.split("?")[0].endswith("/issues") for url in github.paths) is (missing is None)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [target("label:delivery", campaign_id=5), target()], ids=["label", "milestone"])
async def test_unreadable_repository_is_failed_not_missing(value):
    result = await read(Github(readable=False), value)

    assert (result.outcome, result.issues, result.missing) == ("failed", None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("pages,next_link,outcome,issue_pages", [
    (10, None, "complete", 10),
    (11, None, "too_large", 10),
    (11, "https://example.invalid/repos/o/r/issues?page=2", "failed", 1),
])
async def test_more_than_1000_issues_is_too_large(pages, next_link, outcome, issue_pages):
    github = Github(pages=pages, next_link=next_link)

    result = await read(github, target())

    assert result.outcome == outcome
    assert sum("/repos/o/r/issues?" in url for url in github.paths) == issue_pages


@pytest.mark.asyncio
@pytest.mark.parametrize("summary,expected", [
    ({}, None),
    ({"issue_dependencies_summary": {"total_blocked_by": True}}, None),
    ({"issue_dependencies_summary": {"total_blocked_by": -1}}, None),
    ({"issue_dependencies_summary": {"total_blocked_by": 0}}, 0),
    ({"issue_dependencies_summary": {"total_blocked_by": 3}}, 3),
])
async def test_missing_total_blocked_by_is_stored_as_unknown(summary, expected):
    [issue] = (await read(Github([_issue(2, **summary)]), target())).issues

    assert issue.total_blocked_by == expected


@pytest.mark.asyncio
async def test_rate_limit_is_raised_to_the_caller():
    def limited(request):
        return httpx.Response(429, headers={"Retry-After": "60"})

    with pytest.raises(GithubRateLimited):
        await fetch(limited, target())
