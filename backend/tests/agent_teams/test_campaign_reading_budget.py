"""#2679 (DP-C2b): the reading job counts the requests that it sends and leaves a part of the credential's quota.

The real GitHub client and rate-limit service read a fake transport; the job and the service share one clock.
"""
from datetime import timedelta

import httpx
import pytest

from app.services import campaign_reading_job as job_module
from app.services import github_client as client_module
from app.services.github_client import GithubClient
from app.services.github_rate_limit_service import GithubRateLimitService
from tests.agent_teams.test_campaign_reading import T1, Github, database, team  # noqa: F401  (a fixture)
from tests.agent_teams.test_campaign_reading_job import MINUTE, job, poll, sessions, stored  # noqa: F401  (a fixture)

HOUR = timedelta(hours=1)


class Quota(Github):
    """``Github`` with the quota headers of one credential, and the paths of the requests it received."""

    def __init__(self, *args, limit=5000, remaining=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.limit, self.remaining, self.reset_at = limit, remaining, T1 + HOUR

    def __call__(self, request):
        response = super().__call__(request)
        if self.remaining is not None:
            response.headers.update({"x-ratelimit-limit": str(self.limit), "x-ratelimit-remaining": str(self.remaining),
                                     "x-ratelimit-reset": str(int(self.reset_at.timestamp()))})
        return response


@pytest.fixture
def now(monkeypatch):
    """The one clock. Each test has its own rate-limit service, so no quota comes from another test."""
    clock = [T1]
    service = GithubRateLimitService(now=lambda: clock[0])
    monkeypatch.setattr(client_module, "github_rate_limit_service", service)
    monkeypatch.setattr(job_module, "github_rate_limit_service", service)
    return clock


def names(github):
    return [url.split("api.github.com")[1].split("?")[0] for url in github.paths]


@pytest.mark.asyncio
async def test_every_request_is_counted(sessions, now):
    async with sessions() as db:
        await team(db, selector="milestone:v4.7")
        await team(db, selector="label:missing", name="labelled")
        _, unreachable, _ = await team(db, selector="label:down", name="down")
    github = Github(pages=3)

    def handler(request):
        if request.url.path == "/repos/o/r/labels/down":
            github.paths.append(str(request.url))
            raise httpx.ConnectError("fixture", request=request)
        if request.url.path == "/repos/o/r/milestones":  # the milestone is on the second page
            github.paths.append(str(request.url))
            if request.url.params.get("page") != "2":
                link = str(request.url.copy_set_param("page", "2"))
                return httpx.Response(200, json=[{"number": 6, "title": "v4.6"}],
                                      headers={"Link": f'<{link}>; rel="next"'})
            return httpx.Response(200, json=[{"number": 7, "title": "v4.7"}])
        return github(request)

    reader = job(now)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.github.com") as http:
        client = GithubClient(http=http, token="fixture")  # one connection for the job and for other callers
        await reader.poll_once(client=client, sessions=sessions)

        # Two milestone pages, three issue pages, the label and its repository read, and one request that failed.
        assert len(github.paths) == 8
        assert reader.requests_in_the_last_hour() == 8
        assert await stored(sessions, unreachable.id) == "failed"

        await client.get_repository("o", "r")  # not a request of the job
        now[0] = T1 + 2 * MINUTE
        await reader.poll_once(client=client, sessions=sessions)

    assert reader.requests_in_the_last_hour() == len(github.paths) - 1


@pytest.mark.asyncio
async def test_spent_budget_waits_and_keeps_the_reading(sessions, now, monkeypatch):
    async with sessions() as db:
        _, scope, _ = await team(db, selector="milestone:v4.7")
    github, reader = Github(pages=3), job(now)
    await poll(reader, github, sessions)
    cost, first = len(github.paths), await stored(sessions, scope.id)
    monkeypatch.setattr(job_module, "CAMPAIGN_READING_REQUESTS_PER_HOUR", 2 * cost - 1)

    now[0] = T1 + 2 * MINUTE
    github.pages = 1
    await poll(reader, github, sessions)

    assert len(github.paths) == cost and await stored(sessions, scope.id) == first
    now[0] = T1 + HOUR  # the first requests are one hour old
    await poll(reader, github, sessions)
    assert len(github.paths) > cost and await stored(sessions, scope.id) != first


@pytest.mark.asyncio
async def test_waiting_target_is_the_next_one(sessions, now, monkeypatch):
    async with sessions() as db:
        await team(db, selector="milestone:v4.7")  # four requests: the milestones and three issue pages
        await team(db, selector="label:delivery", name="cheap")  # two: the label and one issue page
    github, reader = Github(pages=3), job(now)

    def handler(request):
        github.pages = None if request.url.params.get("labels") else 3
        return github(request)

    await poll(reader, handler, sessions)
    assert len(github.paths) == 6
    monkeypatch.setattr(job_module, "CAMPAIGN_READING_REQUESTS_PER_HOUR", 9)

    now[0] = T1 + 2 * MINUTE  # room for three: enough for the cheap target, not for the one before it
    await poll(reader, handler, sessions)

    assert len(github.paths) == 6
    now[0] = T1 + HOUR
    await poll(reader, handler, sessions)
    assert names(github)[6] == "/repos/o/r/milestones"


async def _second_reading(sessions, now, github):
    """Whether the job reads again one interval after a first reading."""
    async with sessions() as db:
        await team(db, selector="milestone:v4.7")
    reader = job(now)
    await poll(reader, github, sessions)
    sent = len(github.paths)
    assert sent  # the first reading always happens: no quota is known yet
    now[0] = T1 + 2 * MINUTE
    await poll(reader, github, sessions)
    return len(github.paths) > sent


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining,reads", [(500, False), (501, True)], ids=["a tenth is left", "more than a tenth"])
async def test_low_quota_leaves_a_tenth(sessions, now, remaining, reads):
    assert await _second_reading(sessions, now, Quota(remaining=remaining)) is reads


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining,reads", [(6, False), (7, True)], ids=["a tenth is left", "more than a tenth"])
async def test_small_credential_gets_its_first_reading(sessions, now, remaining, reads):
    assert await _second_reading(sessions, now, Quota(limit=60, remaining=remaining)) is reads


@pytest.mark.asyncio
async def test_quota_is_unknown_after_its_reset(sessions, now):
    github = Quota(remaining=100)
    async with sessions() as db:
        await team(db, selector="milestone:v4.7")
    reader = job(now)
    await poll(reader, github, sessions)
    sent = len(github.paths)
    now[0] = T1 + 2 * MINUTE
    await poll(reader, github, sessions)
    assert len(github.paths) == sent

    now[0] = github.reset_at
    await poll(reader, github, sessions)

    assert len(github.paths) > sent
