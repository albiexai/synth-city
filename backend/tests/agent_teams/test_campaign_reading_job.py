"""#2677 (DP-C2a part 1): the job that reads campaigns and stores what it read. Production starts it with #2916.

The real GitHub client reads a fake transport, and the readings are stored in a database file.
"""
import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.models.database import AgentTeamPreset, Campaign, CampaignBacklogReading, TeamGithubScope
from app.services import campaign_reading_job as job_module
from app.services import campaign_reading_service as readings
from app.services.github_client import GithubClient
from app.services.github_rate_limit_service import GithubRateLimited
from tests.agent_teams.test_campaign_reading import T1, Github, _issue, database, team  # noqa: F401  (a fixture)

MINUTE = timedelta(minutes=1)


@pytest_asyncio.fixture
async def sessions(database):  # noqa: F811
    """A session maker that counts its open sessions: the job holds none during a request."""
    maker = await database()

    @asynccontextmanager
    async def counted():
        counted.open += 1
        try:
            async with maker() as db:
                yield db
        finally:
            counted.open -= 1

    counted.open = 0
    return counted


def job(now=None):
    return job_module.CampaignReadingJob(interval_seconds=60, clock=lambda: (now or [T1])[0])


async def poll(reader, handler, sessions):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.github.com") as http:
        await reader.poll_once(client=GithubClient(http=http, token="fixture"), sessions=sessions)


async def stored(sessions, scope_id):
    """The issue numbers, or the outcome of a reading that has none, for the scope's current target."""
    async with sessions() as db:
        found = (await readings.load_readings(db, await readings.current_targets(db, [scope_id]))).values()
        return next((reading.outcome if reading.issues is None else [issue.number for issue in reading.issues]
                     for reading in found), None)


async def switch(sessions, scope, **values):
    """The scope's own columns, and its team's two automation switches."""
    of_team = {name: values.pop(name) for name in ("autonomy_enabled", "dispatch_paused") if name in values}
    async with sessions() as db:
        if values:
            await db.execute(update(TeamGithubScope).where(TeamGithubScope.id == scope.id).values(**values))
        if of_team:
            await db.execute(update(AgentTeamPreset).where(AgentTeamPreset.id == scope.preset_id).values(**of_team))
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("switches", [{"autonomy_enabled": False, "dispatch_paused": True},
                                      {"enabled": False, "autonomy_enabled": True}],
                         ids=["autonomy is off", "repository is disabled"])
async def test_the_switches_stop_only_a_team_without_a_campaign_record(sessions, switches):
    async with sessions() as db:
        _, with_campaign, _ = await team(db, selector="milestone:v4.7")
        _, without, _ = await team(db, name="plain")
    for scope in (with_campaign, without):
        await switch(sessions, scope, **{"enabled": True, "autonomy_enabled": True, **switches})

    await poll(job(), Github([_issue(2)]), sessions)

    assert await stored(sessions, with_campaign.id) == [2]
    assert await stored(sessions, without.id) is None
    await switch(sessions, without, enabled=True, autonomy_enabled=True)
    await poll(job(), Github([_issue(2)]), sessions)
    assert await stored(sessions, without.id) == [2]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,finished", [("finishing", False), ("finished", True)])
async def test_a_campaign_is_read_until_it_is_finished_and_then_its_team_is_read(sessions, status, finished):
    async with sessions() as db:
        _, scope, campaign = await team(db, selector="milestone:v4.7")
        await db.execute(update(Campaign).where(Campaign.id == campaign.id).values(status=status))
        await db.commit()
    await switch(sessions, scope, enabled=True, autonomy_enabled=True)

    await poll(job(), Github([_issue(2)]), sessions)

    async with sessions() as db:
        keys = list(await db.scalars(select(CampaignBacklogReading.campaign_key)))
    # 0 is the reading of a team without an active record.
    assert keys == [0 if finished else campaign.id]


@pytest.mark.asyncio
async def test_shared_answer_is_read_once_and_filtered_twice(sessions):
    async with sessions() as db:
        _, every, _ = await team(db, selector="milestone:v4.7")
        _, rest, _ = await team(db, selector="milestone:v4.7 -label:delivery", name="rest")
    github = Github([_issue(2, "delivery"), _issue(3)])

    async def handler(request):
        assert sessions.open == 0  # no transaction is open during a request
        return github(request)

    await poll(job(), handler, sessions)

    assert (await stored(sessions, every.id), await stored(sessions, rest.id)) == ([2, 3], [3])
    assert len(github.paths) == 2  # the milestones and the issues, once


@pytest.mark.asyncio
async def test_one_failing_scope_does_not_stop_the_others(sessions, monkeypatch):
    monkeypatch.setattr(job_module, "READ_TIMEOUT_SECONDS", 0.5)
    async with sessions() as db:
        _, slow, _ = await team(db, selector="milestone:v4.7")
        _, other, _ = await team(db, selector="milestone:v4.7", name="other")
    await switch(sessions, slow, repo_name="slow")
    github = Github([_issue(2)])

    async def handler(request):
        if request.url.path.startswith("/repos/o/slow/"):
            await asyncio.Event().wait()  # never answers
        return github(request)

    await asyncio.wait_for(poll(job(), handler, sessions), 10)

    assert (await stored(sessions, slow.id), await stored(sessions, other.id)) == ("failed", [2])


@pytest.mark.asyncio
async def test_scope_changed_during_the_read_stores_nothing(sessions):
    async with sessions() as db:
        _, scope, _ = await team(db, selector="milestone:v4.7")
    github = Github([_issue(2)])

    async def handler(request):
        if request.url.path == "/repos/o/r/issues":
            await switch(sessions, scope, repo_name="moved")
        return github(request)

    await poll(job(), handler, sessions)

    assert await stored(sessions, scope.id) is None
    await switch(sessions, scope, repo_name="r")
    assert await stored(sessions, scope.id) is None


@pytest.mark.asyncio
async def test_a_target_is_read_again_only_after_one_interval(sessions):
    async with sessions() as db:
        await team(db, selector="milestone:v4.7")
    github, now = Github([_issue(2)]), [T1]

    for offset, requests in ((timedelta(), 2), (MINUTE, 2), (MINUTE + timedelta(seconds=1), 4)):
        now[0] = T1 + offset
        await poll(job(now), github, sessions)
        assert len(github.paths) == requests


@pytest.mark.asyncio
async def test_a_rate_limit_ends_the_round_and_keeps_the_readings(sessions, monkeypatch):
    async with sessions() as db:
        _, first, _ = await team(db, selector="milestone:v4.7")
        _, second, _ = await team(db, selector="milestone:v4.7", name="second")
    await switch(sessions, second, repo_name="second")

    def both_repositories(request):
        return Github([_issue(2)])(request) if "/o/r/" in request.url.path else httpx.Response(404)

    await poll(job(), both_repositories, sessions)
    before = (await stored(sessions, first.id), await stored(sessions, second.id))
    started = []

    async def limited(client, target):
        started.append(target.scope_id)
        raise GithubRateLimited(T1 + MINUTE, httpx.Request("GET", "https://api.github.com"))

    monkeypatch.setattr(job_module, "fetch_selected", limited)
    await poll(job([T1 + 2 * MINUTE]), both_repositories, sessions)

    assert started == [first.id]
    assert (await stored(sessions, first.id), await stored(sessions, second.id)) == before


@pytest.mark.asyncio
async def test_a_refused_page_is_warned_about_once_for_a_scope_and_only_when_its_attempt_is_stored(sessions, caplog):
    async with sessions() as db:
        _, scope, _ = await team(db, selector="milestone:v4.7")
    github = Github(pages=2, next_link="https://api.github.com/repos/o/r/issues?unexpected=private-cursor")
    now = [T1]
    reader = job(now)  # one job: it remembers the scopes that it warned about

    async def moving(request):
        if request.url.path == "/repos/o/r/issues":
            await switch(sessions, scope, repo_name="moved")
        return github(request)

    def warnings():
        return [record.getMessage() for record in caplog.records if record.name == job_module.logger.name]

    await poll(reader, moving, sessions)  # the scope changes during the read, so nothing is stored
    assert warnings() == []

    await switch(sessions, scope, repo_name="r")
    for offset in (timedelta(), 2 * MINUTE, 4 * MINUTE):
        now[0] = T1 + offset
        await poll(reader, github, sessions)

    assert len(github.paths) == 8  # four reads, each with the milestones and one page
    assert await stored(sessions, scope.id) == "failed"
    assert warnings() == [f"GitHub campaign pagination refused for scope {scope.id}: query changed"]
