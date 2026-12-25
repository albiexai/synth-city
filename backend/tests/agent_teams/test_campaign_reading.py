"""#2676 and #2798: one reading of what a campaign selects in one repository, and its stored copy.

The real GitHub client reads a fake transport, and the readings are stored in a database file.

The campaign start and the two-session case also run on PostgreSQL. It is opt-in: set SYNTH_CITY_TEST_POSTGRES_URL to
an isolated, disposable database (postgresql+asyncpg://...). Hosted CI has no PostgreSQL server, so it skips them.
"""
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.database import AgentTeamPreset, Campaign, FactoryAuditEvent, TeamGithubScope
from app.services import campaign_reading_service as readings
from app.services import campaign_record_service as campaigns
from app.services.factory_audit_service import derive_actor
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
        if path == "/graphql":  # the links of the issues, which test_stored_links.py reads
            return httpx.Response(502)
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


T1 = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
T2 = T1 + timedelta(minutes=5)
PARENT = "https://github.com/o/r/issues/1"


@pytest_asyncio.fixture
async def database(tmp_path):
    """Opens a new engine on one database file each time, as a restarted controller does."""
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
    return preset, scope, campaign


async def only_target(db, scope):
    [found] = await readings.current_targets(db, [scope.id])
    await db.commit()
    return found


async def stored(db, value):
    reading = (await readings.load_readings(db, [value])).get((value.scope_id, value.campaign_key))
    await db.commit()
    return reading


def complete(*numbers):
    return readings.ReadingResult("complete", tuple(
        readings.StoredIssue(n, f"Issue {n}", "open", None, (), "v4.7", None) for n in numbers), None)


NOT_FOUND = readings.ReadingResult("not_found", None, "milestone 'v4.7'")
FAILED = readings.ReadingResult("failed", None, None)


@pytest.mark.asyncio
async def test_complete_reading_survives_a_new_service_object(database):
    github = Github([_issue(2, "delivery", state="closed", state_reason="completed",
                            issue_dependencies_summary={"total_blocked_by": 3}), _issue(3)])
    async with (await database())() as db:
        preset, scope, _ = await team(db)
        first = await only_target(db, scope)
        assert await readings.store_result(db, first, await read(github, first), started_at=T1)

    async with (await database())() as db:
        reading = await stored(db, await only_target(db, scope))
        # The next campaign has its own row, so the earlier reading stays.
        await campaigns.start(db, preset.id, "milestone:v4.7", started_at=T2,
                              actor=derive_actor(actor_kind="operator"))
        assert await stored(db, await only_target(db, scope)) is None
        assert await stored(db, first) == reading

    assert (reading.outcome, reading.missing, reading.observed_at, reading.attempted_at) == ("complete", None, T1, T1)
    assert reading.issues == (
        readings.StoredIssue(2, "Issue 2", "closed", "completed", ("delivery",), "v4.7", 3),
        readings.StoredIssue(3, "Issue 3", "open", None, (), "v4.7", None))


@pytest.mark.asyncio
async def test_older_reading_never_replaces_a_newer_one(db):
    _, scope, _ = await team(db)
    value = await only_target(db, scope)

    assert await readings.store_result(db, value, complete(3), started_at=T2)
    assert not await readings.store_result(db, value, complete(2), started_at=T1)

    reading = await stored(db, value)
    assert ([issue.number for issue in reading.issues], reading.observed_at, reading.attempted_at) == ([3], T2, T2)


@pytest.mark.asyncio
async def test_late_success_does_not_hide_a_newer_not_found(db):
    _, scope, _ = await team(db)
    value = await only_target(db, scope)

    await readings.store_result(db, value, NOT_FOUND, started_at=T2)
    await readings.store_result(db, value, complete(2), started_at=T1)

    reading = await stored(db, value)
    assert ([issue.number for issue in reading.issues], reading.observed_at) == ([2], T1)
    assert (reading.outcome, reading.missing, reading.attempted_at) == ("not_found", "milestone 'v4.7'", T2)


@pytest.mark.asyncio
async def test_failed_reading_keeps_the_issues(db):
    _, scope, _ = await team(db)
    value = await only_target(db, scope)

    await readings.store_result(db, value, complete(2), started_at=T1)
    await readings.store_result(db, value, FAILED, started_at=T2)

    reading = await stored(db, value)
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


@pytest_asyncio.fixture(params=["sqlite", "postgresql"])
async def two_sessions(request, tmp_path):
    """Two session makers on one empty store. The second gives up at once on a lock that the first holds."""
    if request.param == "sqlite":
        url = f"sqlite+aiosqlite:///{tmp_path / 'locks.db'}"
        engines = [create_async_engine(url), create_async_engine(url, connect_args={"timeout": 0.1})]
        schema = None
    else:
        url = os.environ.get("SYNTH_CITY_TEST_POSTGRES_URL", "")
        if not url:
            pytest.skip("Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated PostgreSQL database")
        schema = f"t2798_{uuid4().hex}"
        admin = create_async_engine(url)
        async with admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        engines = [create_async_engine(url, connect_args={"server_settings": {"search_path": schema, **more}})
                   for more in ({}, {"lock_timeout": "200"})]
    try:
        async with engines[0].begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield [async_sessionmaker(engine, expire_on_commit=False) for engine in engines]
    finally:
        for engine in engines:
            await engine.dispose()
        if schema:
            async with admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()


async def select_milestone(db, campaign_id, title):
    await db.execute(update(Campaign).where(Campaign.id == campaign_id).values(selector=f"milestone:{title}"))
    await db.commit()


@pytest.mark.asyncio
async def test_a_campaign_starts_and_records_its_event(two_sessions):
    """#2840: PostgreSQL refused the start, because the event's time had a zone."""
    async with two_sessions[0]() as db:
        _, _, campaign = await team(db, selector="milestone:v4.7")
        await db.commit()
        assert campaign.started_at == T1.replace(tzinfo=None)
        assert await db.scalar(select(FactoryAuditEvent.occurred_at).where(
            FactoryAuditEvent.event_kind == "campaign_started"))


@pytest.mark.asyncio
async def test_the_target_cannot_change_between_its_check_and_the_write(two_sessions, monkeypatch):
    first, second = two_sessions
    async with first() as db, second() as other:
        preset, scope, campaign = await team(db, selector="milestone:v4.7")
        await db.commit()
        preset_id, scope_id, campaign_id = preset.id, scope.id, campaign.id
        value = await only_target(db, scope)
        # Every row that the target comes from: the team, its campaign and the scope.
        writes = [
            update(AgentTeamPreset).where(AgentTeamPreset.id == preset_id).values(parent_issue_url=PARENT),
            update(Campaign).where(Campaign.id == campaign_id).values(selector="milestone:v4.8"),
            update(TeamGithubScope).where(TeamGithubScope.id == scope_id).values(repo_name="moved"),
        ]
        check, refused = readings.current_targets, []

        async def change_after_the_check(session, scope_ids=None):
            found = await check(session, scope_ids)
            for write in writes:
                try:
                    await other.execute(write)
                    await other.commit()
                except DBAPIError:
                    refused.append(write.table.name)
                    await other.rollback()
            return found

        monkeypatch.setattr(readings, "current_targets", change_after_the_check)
        assert await readings.store_result(db, value, complete(2), started_at=T1)
        monkeypatch.setattr(readings, "current_targets", check)

        # A change that is committed before the comparison keeps the last complete reading.
        await select_milestone(db, campaign_id, "v4.8")
        later = await only_target(db, scope)
        await select_milestone(db, campaign_id, "v4.7")
        assert not await readings.store_result(db, later, FAILED, started_at=T2)
        assert [issue.number for issue in (await stored(db, value)).issues] == [2]

    assert refused == ["agent_team_presets", "campaigns", "team_github_scopes"]


@pytest.mark.asyncio
async def test_each_scope_that_selects_something_has_a_target(db):
    _, plain, _ = await team(db, name="plain")
    _, chosen, campaign = await team(db, name="chosen", selector="label:delivery -label:later")
    _, local, _ = await team(db, name="local", milestone=None, parent=PARENT)
    # A parent in another repository has no milestone here. Its reading fails; the scope does not disappear.
    _, foreign, _ = await team(db, name="foreign", milestone=None, parent="https://github.com/Other/Repo/issues/1")
    await team(db, name="nothing", milestone=None)

    found = await readings.current_targets(db)

    assert [(value.scope_id, value.campaign_key, value.selector, value.parent) for value in found] == [
        (plain.id, 0, "milestone:v4.7", None),
        (chosen.id, campaign.id, "label:delivery -label:later", None),
        (local.id, 0, "", ("o/r", 1)),
        (foreign.id, 0, "", ("other/repo", 1)),
    ]
