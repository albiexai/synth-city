"""#2677 (DP-C2a): one job reads campaigns from GitHub and stores what it read, for display only.

The Overview and Work pages answer from the stored readings (#2916). A test instance runs no poller: it calls the job
with its offline client (#2848).

#2679: the job has a request budget. It counts each request that it sends, and it keeps the count and the cost of each
reading in memory, so a restart starts a new hour.
"""
from __future__ import annotations

import asyncio
import copy
import logging
from collections import deque
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone

from sqlalchemy import exists, select

from app.config import settings
from app.database import AsyncSessionLocal
from app.models.database import AgentTeamPreset, Campaign, FactoryContextKey, TeamGithubScope
from app.services import campaign_record_service as campaigns
from app.services.campaign_reading_service import (
    RawReading, ReadingTarget, current_targets, fetch_selected, load_readings, select_issues, store_result,
)
from app.services.github_client import GithubClient, github_client
from app.services.github_rate_limit_service import GithubRateLimited, github_rate_limit_service

logger = logging.getLogger(__name__)

READ_TIMEOUT_SECONDS = 30
_TICK_SECONDS = 10  # how often the job looks for a due target; a target is read at most once per interval
_NEVER = datetime.min.replace(tzinfo=timezone.utc)
CAMPAIGN_READING_REQUESTS_PER_HOUR = 600
CAMPAIGN_READING_RESERVE = 0.1  # this part of the credential's quota stays for dispatch
_HOUR = timedelta(hours=1)
_READING: ContextVar[object] = ContextVar("campaign_reading_job", default=None)  # the job that is reading now


async def _automated_scopes(db) -> set[int]:
    """The scopes that may be read for a team without an active campaign record: enabled, in a team with autonomy on.

    A team with only finished campaigns is such a team (#2916).
    """
    recorded = exists().where(
        Campaign.team_context_key == FactoryContextKey.context_key, FactoryContextKey.key_kind == "team",
        FactoryContextKey.numeric_id == TeamGithubScope.preset_id, FactoryContextKey.retired_at.is_(None),
        Campaign.status.in_(campaigns.OPEN_STATUSES))
    return set(await db.scalars(select(TeamGithubScope.id).join(
        AgentTeamPreset, AgentTeamPreset.id == TeamGithubScope.preset_id,
    ).where(TeamGithubScope.enabled.is_(True), AgentTeamPreset.autonomy_enabled.is_(True), ~recorded)))


class CampaignReadingJob:
    def __init__(self, *, interval_seconds=None, clock=lambda: datetime.now(timezone.utc), every_scope=False):
        # Only the test instance sets every_scope: its seeded teams are idle, so the switches would skip them.
        self.every_scope = every_scope
        self.interval = timedelta(seconds=max(1, interval_seconds or settings.github_dispatch_interval_seconds))
        self.clock = clock
        self._logged_pagination_refusals: set[int] = set()
        self._sent: deque[datetime] = deque()  # one entry for each request of the last hour
        self._requests = 0  # all requests, to find the cost of one reading
        self._costs: dict[tuple, int] = {}  # by fetch key: the requests of its last reading

    def requests_in_the_last_hour(self) -> int:
        cutoff = self.clock() - _HOUR
        while self._sent and self._sent[0] <= cutoff:
            self._sent.popleft()
        return len(self._sent)

    async def _count_request(self, _request) -> None:
        if _READING.get() is self:
            self._sent.append(self.clock())
            self._requests += 1

    def _counted(self, client):
        """The same client, whose sent requests this job counts. The test instance's client sends none."""
        if not isinstance(client, GithubClient):
            return client
        counted = copy.copy(client)

        def connect():
            http = client._client()  # it installs the rate-limit hook first: a request that it stops is not counted
            if self._count_request not in http.event_hooks["request"]:
                http.event_hooks["request"].append(self._count_request)
            return http

        counted._client = connect
        return counted

    def _may_start(self, client, fetch_key: tuple) -> bool:
        """Whether the hour has room for the last cost of this reading, and the credential has quota to spare."""
        room = CAMPAIGN_READING_REQUESTS_PER_HOUR - self.requests_in_the_last_hour()
        if room < self._costs.get(fetch_key, 1):
            return False
        if not isinstance(client, GithubClient):
            return True
        quota = github_rate_limit_service.quota(client._headers().get("Authorization"))  # None: unknown, no block
        return quota is None or quota.remaining > quota.limit * CAMPAIGN_READING_RESERVE

    async def _read(self, client, target: ReadingTarget) -> RawReading:
        before, token = self._requests, _READING.set(self)
        try:
            return await asyncio.wait_for(fetch_selected(client, target), READ_TIMEOUT_SECONDS)
        except TimeoutError:
            return RawReading("failed")
        finally:
            _READING.reset(token)
            if self._requests > before:
                self._costs[target.fetch_key] = self._requests - before

    async def _due(self, db) -> list[ReadingTarget]:
        """The targets whose last attempt started more than one interval ago, oldest first.

        An open campaign is read whatever the scope's and the team's switches say. A finished one is not read. With
        every_scope, each scope that selects something is read.
        """
        automated = await _automated_scopes(db)
        targets = [target for target in await current_targets(db)
                   if self.every_scope or target.campaign_id is not None or target.scope_id in automated]
        stored = await load_readings(db, targets)
        attempted = {}
        for target in targets:
            reading = stored.get((target.scope_id, target.campaign_key))
            attempted[target] = reading.attempted_at if reading else _NEVER
        cutoff = self.clock() - self.interval
        return sorted((target for target in targets if attempted[target] < cutoff),
                      key=lambda target: (attempted[target], target.scope_id))

    async def poll_once(self, *, client, sessions) -> None:
        async with sessions() as db:
            due = await self._due(db)
        client = self._counted(client)
        answers: dict[tuple, tuple[datetime, RawReading]] = {}
        for target in due:
            try:
                if target.fetch_key not in answers:
                    if not self._may_start(client, target.fetch_key):
                        return  # nothing is written, so this target stays first; no later one overtakes it
                    started = self.clock()
                    answers[target.fetch_key] = started, await self._read(client, target)
                started, raw = answers[target.fetch_key]
                async with sessions() as db:
                    stored = await store_result(db, target, select_issues(raw, target), started_at=started)
                if stored and raw.refusal is not None and target.scope_id not in self._logged_pagination_refusals:
                    self._logged_pagination_refusals.add(target.scope_id)
                    logger.warning("GitHub campaign pagination refused for scope %s: %s", target.scope_id, raw.refusal)
            except GithubRateLimited:
                return  # the stored readings stay; the next round tries again
            except Exception as error:  # noqa: BLE001  (one scope never stops the others; its text is never logged)
                logger.warning("Campaign reading unavailable for scope %s: %s", target.scope_id, type(error).__name__)

    @asynccontextmanager
    async def poller(self):
        async def run():
            while True:
                # Wait first: a start that stops at once must not leave a cancelled query and changed database files.
                await asyncio.sleep(_TICK_SECONDS)
                try:
                    await self.poll_once(client=github_client, sessions=AsyncSessionLocal)
                except Exception as error:  # noqa: BLE001  (the next round must still run)
                    logger.warning("Campaign reading round unavailable: %s", type(error).__name__)

        task = asyncio.create_task(run())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


campaign_reading_job = CampaignReadingJob()
