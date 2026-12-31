"""#2677 (DP-C2a): one job reads campaigns from GitHub and stores what it read, for display only.

The Overview and Work pages answer from the stored readings (#2916). A test instance runs no poller: it calls the job
with its offline client (#2848).

#2679: the job has a request budget. It counts each request that it sends, and it keeps the count and the cost of each
reading in memory, so a restart starts a new hour.

#2692: after the campaigns, the job reads the "blocked by" links of their issues, with a budget of their own.

#2693: at last it decides what each unfinished issue waits for, from those links and for display only.
"""
from __future__ import annotations

import asyncio
import copy
import logging
from collections import deque
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
from sqlalchemy import exists, select

from app.config import settings
from app.database import AsyncSessionLocal
from app.models.database import AgentTeamPreset, Campaign, FactoryContextKey, GithubWorkItem, TeamGithubScope
from app.services import campaign_record_service as campaigns
from app.services.host_sign_of_life import progress as loop_progress
from app.services.campaign_reading_service import (
    RawReading, ReadingTarget, current_targets, fetch_selected, load_readings, select_issues, store_result,
)
from app.services.dependency_display_service import DependencyDisplay
from app.services.github_client import MAX_BLOCKED_BY_ISSUES, GithubClient, github_client
from app.services.github_rate_limit_service import GithubRateLimited, github_rate_limit_service
from app.services.issue_links_service import IssueLinks, load_links, read_links, store_links
from app.services.work_item_states import FINISHED_STATUSES

logger = logging.getLogger(__name__)

READ_TIMEOUT_SECONDS = 30
_TICK_SECONDS = 10  # how often the job looks for a due target; a target is read at most once per interval
_NEVER = datetime.min.replace(tzinfo=timezone.utc)
CAMPAIGN_READING_REQUESTS_PER_HOUR = 600
CAMPAIGN_READING_RESERVE = 0.1  # this part of the credential's quota stays for dispatch
_HOUR = timedelta(hours=1)
LINKS_INTERVAL = timedelta(minutes=10)  # a blocker can change without a change of the issue that waits for it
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


@dataclass(frozen=True)
class _LinkedIssue:
    """What the last campaign reading said about an issue. All fields are None for one that no campaign selects."""

    total: int | None = None
    state: str | None = None
    observed_at: datetime | None = None

    @property
    def facts(self) -> tuple:
        return self.total, self.state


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
        # By repository and issue number: the total and the state for which the links were read. GitHub's total in the
        # links can differ from the one in the list for ever, so the two are never compared.
        self._linked_facts: dict[tuple[str, int], tuple] = {}
        self._display = DependencyDisplay(clock=clock, interval=self.interval, reserve=CAMPAIGN_READING_RESERVE)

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

    async def _targets(self, db) -> tuple[list[ReadingTarget], set[int]]:
        """What the job reads: the targets, and the scopes that it reads without an open campaign."""
        automated = await _automated_scopes(db)
        return [target for target in await current_targets(db)
                if self.every_scope or target.campaign_id is not None or target.scope_id in automated], automated

    async def _due(self, db) -> list[ReadingTarget]:
        """The targets whose last attempt started more than one interval ago, oldest first.

        An open campaign is read whatever the scope's and the team's switches say. A finished one is not read. With
        every_scope, each scope that selects something is read.
        """
        targets, _ = await self._targets(db)
        stored = await load_readings(db, targets)
        attempted = {}
        for target in targets:
            reading = stored.get((target.scope_id, target.campaign_key))
            attempted[target] = reading.attempted_at if reading else _NEVER
        cutoff = self.clock() - self.interval
        return sorted((target for target in targets if attempted[target] < cutoff),
                      key=lambda target: (attempted[target], target.scope_id))

    async def poll_once(self, *, client, sessions) -> None:
        await self._read_campaigns(self._counted(client), sessions)
        await self._read_links(client, sessions)  # after them, so that a failure here never costs a campaign reading
        await self._display.refresh(client, sessions, await self._open_issues(sessions))

    async def _open_issues(self, sessions) -> dict[int, dict[int, bool]]:
        """For each scope that the job reads, the open issues of the last reading and whether each was reopened."""
        async with sessions() as db:
            targets, scope_ids = await self._targets(db)
            if self.every_scope:
                scope_ids = set(await db.scalars(select(TeamGithubScope.id)))
            found = {scope_id: {} for scope_id in scope_ids | {target.scope_id for target in targets}}
            stored = await load_readings(db, targets)
        for target in targets:
            reading = stored.get((target.scope_id, target.campaign_key))
            if reading is not None and reading.issues is not None:
                found[target.scope_id] = {
                    issue.number: issue.state_reason == "reopened" for issue in reading.issues if issue.state == "open"}
        return found

    async def _linked_issues(self, db) -> dict[tuple[str, str], dict[int, _LinkedIssue]]:
        """By repository, the issues of the last complete readings and those with an unfinished work item."""
        targets, automated = await self._targets(db)
        names: dict[str, tuple[str, str]] = {}  # two scopes can write one repository in different letters
        found: dict[tuple[str, str], dict[int, _LinkedIssue]] = {}

        def issues_of(owner: str, repo: str) -> dict[int, _LinkedIssue]:
            return found.setdefault(names.setdefault(f"{owner}/{repo}".lower(), (owner, repo)), {})

        stored = await load_readings(db, targets)
        for target in targets:
            reading = stored.get((target.scope_id, target.campaign_key))
            if reading is None or reading.issues is None:
                continue
            issues = issues_of(target.owner, target.repo)
            for issue in reading.issues:
                if issue.number not in issues or issues[issue.number].observed_at < reading.observed_at:
                    issues[issue.number] = _LinkedIssue(issue.total_blocked_by, issue.state, reading.observed_at)
        items = select(TeamGithubScope.repo_owner, TeamGithubScope.repo_name, GithubWorkItem.issue_number).join(
            GithubWorkItem, GithubWorkItem.scope_id == TeamGithubScope.id).where(
            GithubWorkItem.milestone_replaced_at.is_(None), GithubWorkItem.dispatch_status.not_in(FINISHED_STATUSES))
        if not self.every_scope:
            items = items.where(TeamGithubScope.id.in_({target.scope_id for target in targets} | automated))
        for owner, repo, number in await db.execute(items):
            issues_of(owner, repo).setdefault(number, _LinkedIssue())
        return found

    async def _links_due(self, db) -> list[tuple[tuple[str, str], dict[int, _LinkedIssue]]]:
        """By repository, the issues whose links are not known, are ten minutes old, or belong to another total or
        state. The oldest attempt comes first, so what had to wait is next."""
        cutoff = (self.clock() - LINKS_INTERVAL).astimezone(timezone.utc).replace(tzinfo=None)
        result, known = [], {}
        for (owner, repo), issues in (await self._linked_issues(db)).items():
            name, due = f"{owner}/{repo}".lower(), {}
            stored = await load_links(db, name, issues)
            attempts = {number: stored[number].attempted_at if number in stored else datetime.min for number in issues}
            for number in sorted(issues, key=lambda number: (attempts[number], number)):
                issue = issues[number]
                if attempts[number] > cutoff:  # after a restart, a change waits for the ten minutes
                    known[name, number] = facts = self._linked_facts.get((name, number), issue.facts)
                    if facts == issue.facts:
                        continue
                if issue.total == 0 and issue.observed_at.replace(tzinfo=None) <= attempts[number]:
                    continue  # this reading says nothing new, and a write would change nothing
                due[number] = issue
            result.append(((owner, repo), due))
        self._linked_facts = known
        return result

    @staticmethod
    def _links_wait(client) -> bool:
        """Whether GitHub refuses GraphQL requests now, or only the part of the quota is left that the poll needs."""
        if not isinstance(client, GithubClient):
            return False
        authorization = client._headers().get("Authorization")
        try:
            github_rate_limit_service.require_available(authorization, resource="graphql")
        except GithubRateLimited:
            return True
        quota = github_rate_limit_service.quota(authorization, resource="graphql")
        return quota is not None and quota.remaining <= quota.limit * CAMPAIGN_READING_RESERVE

    async def _read_links(self, client, sessions) -> None:
        """Store the links that are due, with at most one batch for each repository in a round."""
        async with sessions() as db:
            due = await self._links_due(db)
        for (owner, repo), issues in due:
            repository = f"{owner}/{repo}".lower()
            attempts: dict[datetime, list[IssueLinks]] = {}
            for number, issue in issues.items():
                if issue.total == 0:  # the campaign reading said so, at its own time
                    attempts.setdefault(issue.observed_at, []).append(
                        IssueLinks((repository, number), "read", True, 0, (), None))
            for started, links in attempts.items():
                await self._store_links(sessions, repository, issues, links, started)
            asked = [number for number, issue in issues.items() if issue.total != 0][:MAX_BLOCKED_BY_ISSUES]
            if asked:
                started = self.clock()
                links = await self._ask_links(client, owner, repo, {number: issues[number].total for number in asked})
                await self._store_links(sessions, repository, issues, links, started)

    async def _store_links(self, sessions, repository: str, issues, links: list[IssueLinks], started: datetime) -> None:
        async with sessions() as db:
            await store_links(db, repository, links, started_at=started)
        self._linked_facts.update({value.issue: issues[value.issue[1]].facts for value in links})

    async def _ask_links(self, client, owner: str, repo: str, totals: dict[int, int | None]) -> list[IssueLinks]:
        """GitHub's answer. An issue is left out when only a limit stopped its requests: it did not fail, and waits for
        a later round. One failed request is a failure, whatever quota is left after it."""
        waiting = set(totals)

        async def read_blocked_by(owner, repo, numbers):
            if self._links_wait(client):  # before each request: one bad issue can cost several
                raise GithubRateLimited(self.clock(), httpx.Request("POST", "https://api.github.com/graphql"))
            try:
                return await client.read_blocked_by(owner, repo, numbers)
            except GithubRateLimited:
                numbers = ()  # they still wait
                raise
            finally:
                waiting.difference_update(numbers)

        try:
            links = await asyncio.wait_for(read_links(
                SimpleNamespace(read_blocked_by=read_blocked_by), owner, repo, totals), READ_TIMEOUT_SECONDS)
        except Exception as error:  # noqa: BLE001  (its text is never logged)
            logger.warning("Issue links unavailable: %s", type(error).__name__)
            links = {number: IssueLinks((f"{owner}/{repo}".lower(), number), "unread", False, total, (), None)
                     for number, total in totals.items()}
            waiting.clear()
        return [value for number, value in links.items() if number not in waiting]

    async def _read_campaigns(self, client, sessions) -> None:
        async with sessions() as db:
            due = await self._due(db)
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
                loop_progress.completed("campaign-reading")

        task = asyncio.create_task(run())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


campaign_reading_job = CampaignReadingJob()
