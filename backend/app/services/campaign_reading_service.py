"""#2676 (DP-C1): what a campaign selects in one repository, as one reading of GitHub.

``fetch_selected`` returns GitHub's answer and ``select_issues`` takes one scope's result from it, so scopes with the
same selection can share the answer. A reading is for display only: no hold or dispatch decision uses it.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Literal

from app.services import campaign_record_service as campaigns
from app.services.campaign_progress_service import IssueKey
from app.services.github_client import GithubCampaignPaginationError
from app.services.github_rate_limit_service import GithubRateLimited

logger = logging.getLogger(__name__)

Outcome = Literal["complete", "failed", "not_found", "too_large"]


@dataclass(frozen=True)
class StoredIssue:
    number: int
    title: str
    state: str
    state_reason: str | None
    labels: tuple[str, ...]
    milestone: str | None
    total_blocked_by: int | None  # None: GitHub did not send it, which never means "no blockers"


@dataclass(frozen=True)
class ReadingTarget:
    scope_id: int
    campaign_id: int | None
    owner: str
    repo: str
    # "label:x", "milestone:y -label:z", or "" for a team with only a parent issue. Without a campaign it is the
    # team's backlog milestone, whose whole title follows "milestone:".
    selector: str
    parent: IssueKey | None  # it is excluded from the result, so it is part of the identity

    @property
    def identity(self) -> str:
        return json.dumps({"repository": f"{self.owner}/{self.repo}".lower(), "selector": self.selector,
                           "parent": self.parent}, sort_keys=True)


@dataclass(frozen=True)
class RawReading:
    outcome: Outcome
    issues: tuple[dict, ...] | None = None
    missing: str | None = None


@dataclass(frozen=True)
class ReadingResult:
    outcome: Outcome
    issues: tuple[StoredIssue, ...] | None
    missing: str | None  # "milestone 'v4.7'" or "label 'x'"


def _total_blocked_by(issue: dict) -> int | None:
    summary = issue.get("issue_dependencies_summary")
    total = summary.get("total_blocked_by") if isinstance(summary, dict) else None
    return total if type(total) is int and total >= 0 else None


def parse_issues(issues, *, repository: str, parent: IssueKey | None,
                 selector: campaigns.CampaignSelector | None) -> tuple[StoredIssue, ...] | None:
    """One repository's selected issues by number, without pull requests, the parent and the excluded label.

    None when an entry is malformed or two entries for one issue disagree.
    """
    observed = {}
    parent_number = parent[1] if parent and parent[0] == repository.lower() else None
    for issue in issues:
        if not isinstance(issue, dict):
            return None
        if "pull_request" in issue:
            continue
        number, labels, state = issue.get("number"), issue.get("labels"), issue.get("state")
        if (type(number) is not int or number <= 0 or state not in ("open", "closed") or not isinstance(labels, list)
                or not all(isinstance(label, dict) and isinstance(label.get("name"), str) for label in labels)):
            return None
        if number == parent_number or (selector is not None and selector.excludes(labels)):
            continue
        title, state_reason = issue.get("title"), issue.get("state_reason")
        value = StoredIssue(number, title if isinstance(title, str) else f"#{number}", state,
                            state_reason if isinstance(state_reason, str) else None,
                            tuple(sorted({label["name"] for label in labels})),
                            campaigns.milestone_title(issue), _total_blocked_by(issue))
        if number in observed and observed[number] != value:
            return None
        observed[number] = value
    return tuple(observed[number] for number in sorted(observed))


def _selection(target: ReadingTarget) -> campaigns.CampaignSelector | None:
    if not target.selector:
        return None
    if target.campaign_id is None:
        # A backlog milestone is a title, not campaign syntax: "-label:" in it is part of the title.
        return campaigns.CampaignSelector("milestone", target.selector.removeprefix("milestone:"))
    return campaigns.parse_selector(target.selector)


async def _fetch(client, target: ReadingTarget) -> RawReading:
    owner, repo, selection = target.owner, target.repo, _selection(target)
    if selection is not None and selection.kind == "label":
        if not await client.label_exists(owner, repo, selection.value):
            # GitHub answers 404 for a missing label and for an unreadable repository. This read raises for the latter.
            await client.get_repository(owner, repo)
            return RawReading("not_found", missing=f"label '{selection.value}'")
        return RawReading("complete", tuple(await client.list_label_issues(owner, repo, selection.value)))
    if selection is not None:
        numbers = [milestone["number"] for milestone in await client.list_milestones(owner, repo)
                   if milestone["title"] == selection.value]
        if not numbers:
            return RawReading("not_found", missing=f"milestone '{selection.value}'")
        if len(numbers) != 1:
            return RawReading("failed")
        number = numbers[0]
    else:
        # Another repository's parent has no milestone here: its number would name an unrelated issue.
        if target.parent is None or target.parent[0] != f"{owner}/{repo}".lower():
            return RawReading("failed")
        issue = await client.get_issue(owner, repo, target.parent[1])
        milestone = issue.get("milestone") if isinstance(issue, dict) else None
        number = milestone.get("number") if isinstance(milestone, dict) else None
        if type(number) is not int or number <= 0:
            return RawReading("failed")
    return RawReading("complete", tuple(await client.list_milestone_issues(owner, repo, number)))


async def fetch_selected(client, target: ReadingTarget) -> RawReading:
    """GitHub's answer for one target, not yet filtered for a scope. A rate limit is raised to the caller."""
    try:
        return await _fetch(client, target)
    except GithubRateLimited:
        raise
    except GithubCampaignPaginationError as exc:
        return RawReading("too_large" if exc.reason == "bound exceeded" else "failed")
    except Exception as exc:  # noqa: BLE001  (any other unreadable answer is "failed"; its text is never logged)
        logger.warning("Campaign reading failed for scope %s: %s", target.scope_id, type(exc).__name__)
        return RawReading("failed")


def select_issues(raw: RawReading, target: ReadingTarget) -> ReadingResult:
    """One scope's result from GitHub's answer."""
    if raw.outcome != "complete":
        return ReadingResult(raw.outcome, None, raw.missing)
    issues = parse_issues(raw.issues, repository=f"{target.owner}/{target.repo}", parent=target.parent,
                          selector=_selection(target))
    return ReadingResult("failed" if issues is None else "complete", issues, None)
