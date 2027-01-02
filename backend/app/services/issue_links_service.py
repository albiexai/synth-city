"""Read the "blocked by" links of issues from GitHub, and store them for the pages (#2692).

It decides nothing. What could not be read is ``unread`` and what may be missing is not ``complete``: neither is ever
the same as "no links". The stored links are for display only: a start reads GitHub.
"""
from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Literal

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import GithubIssueLinks
from app.services.campaign_progress_service import IssueKey
from app.services.github_client import (
    MAX_BLOCKED_BY_ISSUES, GithubClient, GithubClientResponseError, is_positive_int,
)
from app.services.github_rate_limit_service import GithubRateLimited

# Enough to find one bad issue among 100, which needs 14. It also bounds what an outage can cost.
MAX_EXTRA_REQUESTS = 16
# "owner/name" in GitHub's characters. A part of dots only is a path, not a name.
_REPOSITORY = re.compile(r"(?!\.+/)[A-Za-z0-9_.-]+/(?!\.+\Z)[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class Blocker:
    repository: str  # "owner/name" in lower case, as in IssueKey
    repository_id: int | None
    number: int
    title: str
    state: Literal["open", "closed"]
    state_reason: str | None  # COMPLETED, NOT_PLANNED, DUPLICATE, REOPENED; another text is kept as it is


@dataclass(frozen=True)
class IssueLinks:
    issue: IssueKey
    status: Literal["read", "unread"]
    complete: bool  # every link is in `blockers`
    total: int | None  # GitHub's count of the links; for an unread issue the count that the caller had
    blockers: tuple[Blocker, ...]
    read_at: datetime | None  # naive UTC, before the request; None when unread


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def total_blocked_by(issue: dict) -> int | None:
    """The number of links that a REST issue names. ``None`` means "not known", never "none"."""
    summary = issue.get("issue_dependencies_summary")
    return _count(summary.get("total_blocked_by")) if isinstance(summary, dict) else None


def blocker_from(repository: str, repository_id: int | None, issue: dict) -> Blocker:
    """Read one blocker from a GraphQL node or a REST issue. A missing or malformed field raises."""
    number, title, state = issue.get("number"), issue.get("title"), issue.get("state")
    # An issue without the field is refused: a reopened blocker must not look like one that stayed open.
    reason = issue.get("stateReason", issue.get("state_reason", False))
    if not (
        isinstance(repository, str) and _REPOSITORY.fullmatch(repository)
        and (repository_id is None or is_positive_int(repository_id))
        and is_positive_int(number) and isinstance(title, str)
        and isinstance(state, str) and state.lower() in ("open", "closed")
        and (reason is None or isinstance(reason, str))
    ):
        raise GithubClientResponseError("GitHub blocker was invalid")
    return Blocker(repository.lower(), repository_id, number, title, state.lower(), reason and reason.upper())


def _links_from(issue: IssueKey, answer: dict | None, read_at: datetime) -> IssueLinks | None:
    """Read one issue of the answer, or ``None`` when it is not this issue or has no list of links."""
    if answer is None or type(answer.get("number")) is not int or answer["number"] != issue[1]:
        return None
    connection, summary = answer.get("blockedBy"), answer.get("issueDependenciesSummary")
    nodes = connection.get("nodes") if isinstance(connection, dict) else None
    if not isinstance(nodes, list):
        return None
    blockers = []
    every_node_read = True
    for node in nodes:
        repository = node.get("repository") if isinstance(node, dict) else None
        try:
            if not isinstance(repository, dict):
                raise GithubClientResponseError("GitHub blocker had no repository")
            blockers.append(blocker_from(repository.get("nameWithOwner"), repository.get("databaseId"), node))
        except GithubClientResponseError:
            every_node_read = False
    page, total = connection.get("pageInfo"), _count(connection.get("totalCount"))
    complete = (
        isinstance(page, dict) and page.get("hasNextPage") is False
        and every_node_read
        and len({(blocker.repository, blocker.number) for blocker in blockers}) == len(blockers)
        and total == len(nodes)
        and isinstance(summary, dict) and _count(summary.get("totalBlockedBy")) == len(nodes)
    )
    return IssueLinks(issue, "read", complete, total, tuple(blockers), read_at)


async def read_links(
    client: GithubClient, owner: str, repo: str, totals: Mapping[int, int | None],
) -> dict[int, IssueLinks]:
    """Read the links of the issues in ``totals``, which has the REST count of each one (``total_blocked_by``).

    A confirmed count of 0 needs no request. An unknown count is asked like any other. A key that is no issue number
    stays unread and is not asked. Every batch is asked once; then the failed ones are halved, because GitHub refuses a
    whole query for one issue that it cannot find.
    """
    repository, started_at = f"{owner}/{repo}".lower(), datetime.utcnow()
    links = {
        number: IssueLinks((repository, number), "read", True, 0, (), started_at)
        if is_positive_int(number) and _count(total) == 0
        else IssueLinks((repository, number), "unread", False, _count(total), (), None)
        for number, total in totals.items()
    }
    asked = [number for number, value in links.items() if value.status == "unread" and is_positive_int(number)]
    batches = deque(asked[start:start + MAX_BLOCKED_BY_ISSUES] for start in range(0, len(asked), MAX_BLOCKED_BY_ISSUES))
    requests_left = len(batches) + MAX_EXTRA_REQUESTS
    while batches and requests_left:
        requests_left -= 1
        batch, read_at = batches.popleft(), datetime.utcnow()
        try:
            answers = await client.read_blocked_by(owner, repo, batch)
        except GithubRateLimited:
            break
        except (httpx.HTTPError, GithubClientResponseError):
            if len(batch) > 1:
                half = len(batch) // 2
                batches.extend((batch[:half], batch[half:]))
            continue
        for number in batch:
            links[number] = _links_from((repository, number), answers.get(number), read_at) or links[number]
    return links


@dataclass(frozen=True)
class StoredLinks:
    links: IssueLinks  # unread and never complete after a failed attempt, with the blockers of the last reading
    attempted_at: datetime  # naive UTC, the start of the last attempt


async def store_links(
    db: AsyncSession, repository: str, links: Iterable[IssueLinks], *, started_at: datetime,
) -> None:
    """Store one attempt for each issue, only where it started after the stored one. Commits.

    A failed attempt changes the status and the time of the attempt, and nothing else of an issue that was read before.
    The read and the unread issues are committed apart: each row stands alone, and a transaction with one statement
    takes its rows in one order, so two writers cannot lock each other.
    """
    started = started_at.astimezone(timezone.utc).replace(tzinfo=None)
    insert = postgres_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    statement = insert(GithubIssueLinks.__table__)
    rows = {"read": [], "unread": []}
    for value in sorted(links, key=lambda value: value.issue):  # the order in which every writer takes the rows
        rows[value.status].append({
            "repository": repository.lower(), "issue_number": value.issue[1], "status": value.status,
            "complete": value.complete, "total": value.total, "attempted_at": started,
            "blockers": [asdict(blocker) for blocker in value.blockers],
            "read_at": started if value.status == "read" else None,
        })
    for changed, values in (
        (("status", "complete", "total", "blockers", "read_at", "attempted_at"), rows["read"]),
        (("status", "attempted_at"), rows["unread"]),
    ):
        if values:
            await db.execute(statement.on_conflict_do_update(
                index_elements=["repository", "issue_number"],
                set_={name: statement.excluded[name] for name in changed},
                where=GithubIssueLinks.attempted_at < statement.excluded.attempted_at,
            ), values)
            await db.commit()  # the other statement must not wait while this one keeps its rows locked


async def load_links(db: AsyncSession, repository: str, numbers: Iterable[int]) -> dict[int, StoredLinks]:
    """The stored links of these issues, for display only. An issue that was never tried is not in the answer."""
    name = repository.lower()
    rows = await db.scalars(select(GithubIssueLinks).where(
        GithubIssueLinks.repository == name, GithubIssueLinks.issue_number.in_(set(numbers)),
    ).execution_options(populate_existing=True))
    return {row.issue_number: StoredLinks(IssueLinks(
        (name, row.issue_number), row.status, row.complete and row.status == "read", row.total,
        tuple(Blocker(**blocker) for blocker in row.blockers), row.read_at,
    ), row.attempted_at) for row in rows}
