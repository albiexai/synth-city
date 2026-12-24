"""#2677 (DP-C2a): one job reads campaigns from GitHub and stores what it read, for display only.

The Overview and Work pages answer from the stored readings (#2916). A test instance runs no poller: it calls the job
with its offline client (#2848).
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone

from sqlalchemy import exists, select

from app.config import settings
from app.database import AsyncSessionLocal
from app.models.database import AgentTeamPreset, Campaign, FactoryContextKey, TeamGithubScope
from app.services import campaign_record_service as campaigns
from app.services.campaign_reading_service import (
    RawReading, ReadingTarget, current_targets, fetch_selected, load_readings, select_issues, store_result,
)
from app.services.github_client import github_client
from app.services.github_rate_limit_service import GithubRateLimited

logger = logging.getLogger(__name__)

READ_TIMEOUT_SECONDS = 30
_TICK_SECONDS = 10  # how often the job looks for a due target; a target is read at most once per interval
_NEVER = datetime.min.replace(tzinfo=timezone.utc)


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
        answers: dict[tuple, tuple[datetime, RawReading]] = {}
        for target in due:
            try:
                if target.fetch_key not in answers:
                    started = self.clock()
                    try:
                        raw = await asyncio.wait_for(fetch_selected(client, target), READ_TIMEOUT_SECONDS)
                    except TimeoutError:
                        raw = RawReading("failed")
                    answers[target.fetch_key] = started, raw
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
