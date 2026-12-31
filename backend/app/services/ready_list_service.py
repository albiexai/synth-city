"""Read the complete list of ready issues, and confirm each waiting issue that the list does not hold.

It writes nothing and starts nothing. A list that cannot be read to its end raises: a part is never used as the whole.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import GithubMilestoneWait, GithubWorkItem, TeamGithubScope
from app.services.github_client import GithubClient, GithubClientResponseError
from app.services.github_rate_limit_service import GithubRateLimited

# The current rows that an issue missing from the list can still change.
_WAITING_STATUSES = ("pending", "failed", "escalated")


@dataclass(frozen=True)
class ReadyList:
    """One reading. ``read_started_at`` is naive UTC, like the times in the database."""

    listed: Mapping[int, dict]  # open, with the ready label: the only issues that admission may use
    confirmed: Mapping[int, dict]  # absent from the list and read one by one, in any state
    unreadable: frozenset[int]  # absent from the list and not confirmed: nothing may follow from it
    read_started_at: datetime

    def issue(self, number: int) -> dict | None:
        return self.listed.get(number) or self.confirmed.get(number)


def _updated_at(issue: dict) -> datetime:
    return datetime.fromisoformat(issue["updated_at"].replace("Z", "+00:00"))


def _require_issue(issue: dict, repository: str) -> None:
    """Refuse an issue whose identity, text, state, labels, milestone or time is missing or malformed."""
    state, labels, milestone = issue.get("state"), issue.get("labels"), issue.get("milestone", False)
    if type(issue.get("number")) is not int:
        raise GithubClientResponseError("GitHub ready issue number was invalid")
    if str(issue.get("repository_url", "")).casefold() != f"https://api.github.com/repos/{repository}".casefold():
        raise GithubClientResponseError("GitHub ready issue repository was invalid")
    address = f"https://github.com/{repository}/issues/{issue['number']}"
    if str(issue.get("html_url", "")).casefold() != address.casefold():
        raise GithubClientResponseError("GitHub ready issue address was invalid")
    if not isinstance(issue.get("title"), str) or not issue["title"].strip():
        raise GithubClientResponseError("GitHub ready issue title was invalid")
    if not isinstance(state, str) or state not in {"open", "closed"}:
        raise GithubClientResponseError("GitHub ready issue state was invalid")
    if not isinstance(labels, list) or not all(
            isinstance(label, dict) and isinstance(label.get("name"), str) for label in labels):
        raise GithubClientResponseError("GitHub ready issue labels were invalid")
    if milestone is not None and not (
            isinstance(milestone, dict) and type(milestone.get("number")) is int
            and isinstance(milestone.get("title"), str)):
        raise GithubClientResponseError("GitHub ready issue milestone was invalid")
    try:
        zone = _updated_at(issue).tzinfo
    except (KeyError, AttributeError, TypeError, ValueError):
        zone = None
    if zone is None:
        raise GithubClientResponseError("GitHub ready issue time was invalid")


def absent_rows(db: AsyncSession, scope: TeamGithubScope) -> Callable[[set[int]], Awaitable[set[int]]]:
    """Find the waiting rows of a scope that the list does not hold, whatever their mark, hold or pause state."""
    scope_id = scope.id

    async def absent(listed: set[int]) -> set[int]:
        rows = set(await db.scalars(select(GithubWorkItem.issue_number).where(
            GithubWorkItem.scope_id == scope_id,
            GithubWorkItem.milestone_replaced_at.is_(None),
            GithubWorkItem.dispatch_status.in_(_WAITING_STATUSES),
        )))
        rows.update(await db.scalars(select(GithubMilestoneWait.issue_number).where(
            GithubMilestoneWait.scope_id == scope_id, GithubMilestoneWait.milestone_title.is_not(None),
        )))
        # The confirmations follow. GitHub is never asked inside a database transaction.
        await db.commit()
        return rows - listed

    return absent


async def read_issue(client: GithubClient, repository: str, number: int) -> dict | None:
    """One issue in any state. ``None``: it is not there, or it could not be read. A REST limit raises."""
    try:
        issue = await client.get_issue(*repository.split("/"), number)
        if issue is not None:
            _require_issue(issue, repository)
        return issue
    except GithubRateLimited:
        raise
    except (httpx.HTTPError, GithubClientResponseError):
        return None


def has_ready_label(labels: Iterable[str], *ready_labels: str | None) -> bool:
    """Whether one of an issue's labels is one of these ready labels.

    GitHub does not distinguish upper and lower case in the name of a label, so this does not either.
    """
    wanted = {label.casefold() for label in ready_labels if label}
    return any(label.casefold() in wanted for label in labels)


async def read_ready_list(
    client: GithubClient, scope: TeamGithubScope, *, absent: Callable[[set[int]], Awaitable[Collection[int]]],
) -> ReadyList:
    owner, repo, ready_label = scope.repo_owner, scope.repo_name, scope.dispatch_label
    repository = f"{owner}/{repo}"
    read_started_at = datetime.utcnow()

    newest: dict[int, dict] = {}
    for issue in await client.list_ready_issues(owner, repo, ready_label):
        _require_issue(issue, repository)
        # An issue can move between two pages while the list is read.
        seen = newest.get(issue["number"])
        if seen is None or _updated_at(issue) >= _updated_at(seen):
            newest[issue["number"]] = issue
    listed = {
        number: issue for number, issue in newest.items()
        if issue["state"] == "open" and has_ready_label((label["name"] for label in issue["labels"]), ready_label)
    }

    confirmed: dict[int, dict] = {}
    unreadable: set[int] = set()
    for number in sorted(await absent(set(listed))):
        issue = await read_issue(client, repository, number)
        if issue is None:
            unreadable.add(number)
        else:
            confirmed[number] = issue
    return ReadyList(listed, confirmed, frozenset(unreadable), read_started_at)
