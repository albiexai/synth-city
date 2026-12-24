"""#2676: the last complete campaign reading per repository scope and campaign.

The real GitHub client reads a fake transport, and the readings are stored in a database file.
"""
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.database import AgentTeamPreset, TeamGithubScope
from app.services import campaign_reading_service as readings
from app.services import campaign_record_service as campaigns
from app.services.factory_audit_service import derive_actor
from app.services.github_client import GithubClient
from app.services.github_rate_limit_service import GithubRateLimited


T1 = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
T2 = T1 + timedelta(minutes=5)
PARENT = "https://github.com/o/r/issues/1"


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
            return httpx.Response(200, json=_issue(1, milestone=(7, "v4.7")))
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


async def fetch(github, target):
    async with httpx.AsyncClient(transport=httpx.MockTransport(github), base_url="https://api.github.com") as http:
        return await readings.fetch_selected(GithubClient(http=http, token="fixture"), target)


async def read(github, target):
    return readings.select_issues(await fetch(github, target), target)


@pytest_asyncio.fixture
async def database(tmp_path):
    engines = []

    async def open_sessions():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'readings.db'}")
        engines.append(engine)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        return async_sessionmaker(engine, expire_on_commit=False)

    try:
        yield open_sessions
    finally:
        for engine in engines:
            await engine.dispose()


@pytest_asyncio.fixture
async def db(database):
    async with (await database())() as session:
        yield session


async def team(db, *, milestone="v4.7", parent=None, selector=None, name="team"):
    preset = AgentTeamPreset(name=name, backlog_milestone=milestone, parent_issue_url=parent)
    db.add(preset)
    await db.flush()
    scope = TeamGithubScope(preset_id=preset.id, repo_owner="o", repo_name="r", repo_path=f"/tmp/{name}")
    db.add(scope)
    await db.commit()
    campaign = None
    if selector is not None:
        campaign = await campaigns.start(db, preset.id, selector, started_at=T1,
                                         actor=derive_actor(actor_kind="operator"))
        await db.commit()
    return preset, scope, campaign


async def only_target(db, scope):
    [target] = await readings.current_targets(db, [scope.id])
    await db.commit()
    return target


async def stored(db, target):
    value = (await readings.load_readings(db, [target])).get((target.scope_id, target.campaign_id or 0))
    await db.commit()
    return value


def complete(*numbers):
    return readings.ReadingResult("complete", tuple(
        readings.StoredIssue(n, f"Issue {n}", "open", None, (), "v4.7", None) for n in numbers), None)


NOT_FOUND = readings.ReadingResult("not_found", None, "milestone 'v4.7'")
FAILED = readings.ReadingResult("failed", None, None)


@pytest.mark.asyncio
async def test_complete_reading_survives_a_new_service_object(database):
    github = Github([_issue(2, "delivery", "area:x", state="closed", state_reason="completed",
                            issue_dependencies_summary={"total_blocked_by": 3})])
    async with (await database())() as db:
        _, scope, _ = await team(db, selector="label:delivery")
        target = await only_target(db, scope)
        assert await readings.store_result(db, target, await read(github, target), started_at=T1)

    async with (await database())() as db:
        reading = await stored(db, await only_target(db, scope))

    assert (reading.outcome, reading.missing, reading.observed_at, reading.attempted_at) == ("complete", None, T1, T1)
    assert reading.issues == (readings.StoredIssue(
        2, "Issue 2", "closed", "completed", ("area:x", "delivery"), "v4.7", 3),)


@pytest.mark.asyncio
async def test_older_reading_never_replaces_a_newer_one(db):
    _, scope, _ = await team(db)
    target = await only_target(db, scope)

    assert await readings.store_result(db, target, complete(3), started_at=T2)
    assert not await readings.store_result(db, target, complete(2), started_at=T1)

    reading = await stored(db, target)
    assert ([issue.number for issue in reading.issues], reading.observed_at, reading.attempted_at) == ([3], T2, T2)


@pytest.mark.asyncio
async def test_late_success_does_not_hide_a_newer_not_found(db):
    _, scope, _ = await team(db)
    target = await only_target(db, scope)

    await readings.store_result(db, target, NOT_FOUND, started_at=T2)
    await readings.store_result(db, target, complete(2), started_at=T1)

    reading = await stored(db, target)
    assert ([issue.number for issue in reading.issues], reading.observed_at) == ([2], T1)
    assert (reading.outcome, reading.missing, reading.attempted_at) == ("not_found", "milestone 'v4.7'", T2)


@pytest.mark.asyncio
async def test_failed_reading_keeps_the_issues(db):
    _, scope, _ = await team(db)
    target = await only_target(db, scope)

    await readings.store_result(db, target, complete(2), started_at=T1)
    await readings.store_result(db, target, FAILED, started_at=T2)

    reading = await stored(db, target)
    assert ([issue.number for issue in reading.issues], reading.observed_at) == ([2], T1)
    assert (reading.outcome, reading.attempted_at) == ("failed", T2)


async def change_target(db, preset, scope, campaign, change):
    if change == "milestone":
        preset.backlog_milestone = "v4.8"
    elif change == "excluded label":
        await campaigns.adjust_selector(db, campaign.id, selector="milestone:v4.7 -label:later",
                                        expected_selector="milestone:v4.7", actor=derive_actor(actor_kind="operator"))
    elif change == "parent issue":
        preset.parent_issue_url = PARENT
    elif change == "repository":
        scope.repo_name = "moved"
    else:  # A campaign starts with the same selection that the team's backlog milestone had.
        await campaigns.start(db, preset.id, "milestone:v4.7", started_at=T2,
                              actor=derive_actor(actor_kind="operator"))
    await db.commit()


CHANGES = ["milestone", "excluded label", "parent issue", "repository"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [*CHANGES, "campaign started"])
async def test_slow_reading_of_the_old_target_writes_nothing(db, change):
    preset, scope, campaign = await team(db, selector="milestone:v4.7" if change == "excluded label" else None)
    old = await only_target(db, scope)
    await change_target(db, preset, scope, campaign, change)

    assert not await readings.store_result(db, old, complete(2), started_at=T1)

    assert await stored(db, old) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", CHANGES)
async def test_reading_for_another_target_is_never_returned(db, change):
    preset, scope, campaign = await team(db, selector="milestone:v4.7" if change == "excluded label" else None)
    old = await only_target(db, scope)
    await readings.store_result(db, old, complete(2), started_at=T2)
    await change_target(db, preset, scope, campaign, change)
    new = await only_target(db, scope)

    assert await stored(db, new) is None
    # The row of the other target is replaced as a whole, even by an earlier start without issues.
    assert await readings.store_result(db, new, FAILED, started_at=T1)
    reading = await stored(db, new)
    assert (reading.issues, reading.observed_at, reading.attempted_at) == (None, None, T1)


@pytest.mark.asyncio
async def test_one_answer_is_filtered_for_each_scope(db):
    _, first, _ = await team(db, parent=PARENT)
    _, second, _ = await team(db, parent="https://github.com/o/r/issues/2", name="other")
    one, two = await only_target(db, first), await only_target(db, second)
    raw = await fetch(Github([_issue(1), _issue(2), _issue(3), _issue(4, pull_request={})]), one)

    assert [issue.number for issue in readings.select_issues(raw, one).issues] == [2, 3]
    assert [issue.number for issue in readings.select_issues(raw, two).issues] == [1, 3]


@pytest.mark.asyncio
async def test_team_with_only_a_parent_issue_reads_the_parent_milestone(db):
    _, scope, _ = await team(db, milestone=None, parent=PARENT)
    target = await only_target(db, scope)

    result = await read(Github([_issue(1), _issue(2)]), target)

    assert (target.selector, result.outcome, [issue.number for issue in result.issues]) == ("", "complete", [2])


@pytest.mark.asyncio
@pytest.mark.parametrize("milestones,expected", [
    (((7, "v4.6"),), ("not_found", "milestone 'v4.7'")),
    (((7, "v4.7"), (8, "v4.7")), ("failed", None)),
])
async def test_missing_milestone_is_named(db, milestones, expected):
    _, scope, _ = await team(db)

    result = await read(Github(milestones=milestones), await only_target(db, scope))

    assert (result.outcome, result.missing) == expected
    assert result.issues is None


@pytest.mark.asyncio
async def test_renamed_label_is_not_an_empty_campaign(db):
    _, scope, _ = await team(db, selector="label:delivery")
    github = Github(labels=("shipping",))

    result = await read(github, await only_target(db, scope))

    assert (result.outcome, result.issues, result.missing) == ("not_found", None, "label 'delivery'")
    assert not any(url.split("?")[0].endswith("/issues") for url in github.paths)


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", ["label:delivery", "milestone:v4.7"])
async def test_unreadable_repository_is_failed_not_missing(db, selector):
    _, scope, _ = await team(db, selector=selector)

    result = await read(Github(readable=False), await only_target(db, scope))

    assert (result.outcome, result.issues, result.missing) == ("failed", None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("pages,next_link,outcome,issue_pages", [
    (10, None, "complete", 10),
    (11, None, "too_large", 10),
    (11, "https://example.invalid/repos/o/r/issues?page=2", "failed", 1),
])
async def test_more_than_1000_issues_is_too_large(db, pages, next_link, outcome, issue_pages):
    _, scope, _ = await team(db)
    github = Github(pages=pages, next_link=next_link)

    result = await read(github, await only_target(db, scope))

    assert result.outcome == outcome
    assert sum("/repos/o/r/issues?" in url for url in github.paths) == issue_pages


@pytest.mark.asyncio
@pytest.mark.parametrize("summary,expected", [
    ({}, None),
    ({"issue_dependencies_summary": {"total_blocked_by": True}}, None),
    ({"issue_dependencies_summary": {"total_blocked_by": -1}}, None),
    ({"issue_dependencies_summary": {"total_blocked_by": 0}}, 0),
])
async def test_missing_total_blocked_by_is_stored_as_unknown(db, summary, expected):
    _, scope, _ = await team(db)
    target = await only_target(db, scope)

    await readings.store_result(db, target, await read(Github([_issue(2, **summary)]), target), started_at=T1)

    [issue] = (await stored(db, target)).issues
    assert issue.total_blocked_by == expected


@pytest.mark.asyncio
async def test_rate_limit_leaves_the_reading_to_the_caller(db):
    _, scope, _ = await team(db)
    target = await only_target(db, scope)

    def limited(request):
        return httpx.Response(429, headers={"Retry-After": "60"})

    with pytest.raises(GithubRateLimited):
        await fetch(limited, target)
