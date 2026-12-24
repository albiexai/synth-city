"""#2676 and #2798 (DP-C1, DP-C1b): what a campaign selects in one repository, as one reading of GitHub.

``fetch_selected`` returns GitHub's answer and ``select_issues`` takes one scope's result from it, so scopes with the
same selection can share the answer. ``store_result`` keeps the last complete result for the scope's current target.
A reading is for display only: no hold or dispatch decision uses it.
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Literal

from sqlalchemy import select, update

from app.models.database import AgentTeamPreset, Campaign, CampaignBacklogReading, TeamGithubScope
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

    @property
    def campaign_key(self) -> int:
        return self.campaign_id or 0

    @property
    def fetch_key(self) -> tuple:
        """Targets with the same key share GitHub's answer. Exclusions apply afterwards, for each scope."""
        selection = _selection(self)
        repository = f"{self.owner}/{self.repo}".lower()
        return (repository, selection.kind, selection.value) if selection else (repository, "parent", self.parent)


@dataclass(frozen=True)
class RawReading:
    outcome: Outcome
    issues: tuple[dict, ...] | None = None
    missing: str | None = None
    refusal: str | None = None  # why a campaign page was refused; a fixed reason, safe to log


@dataclass(frozen=True)
class ReadingResult:
    outcome: Outcome
    issues: tuple[StoredIssue, ...] | None
    missing: str | None  # "milestone 'v4.7'" or "label 'x'"


@dataclass(frozen=True)
class StoredReading:
    target: str
    issues: tuple[StoredIssue, ...] | None
    observed_at: datetime | None  # start of the complete reading that gave the issues
    attempted_at: datetime  # start of the last attempt, which gave the outcome
    outcome: Outcome
    missing: str | None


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


def targets_of(scopes) -> list[ReadingTarget]:
    """What these scope rows select. A scope with nothing to select has no target."""
    from app.services.agent_team_campaign_service import _parent

    targets = []
    for scope in scopes:
        url = _parent(scope.parent_issue_url)
        parent = (f"{url[0]}/{url[1]}".lower(), url[2]) if url else None
        if scope.campaign_selector:
            selected = campaigns.parse_selector(scope.campaign_selector)
            selector = f"{selected.kind}:{selected.value}"
            if selected.excluded_label is not None:
                selector += f" -label:{selected.excluded_label}"
        else:
            selector = f"milestone:{scope.backlog_milestone}" if scope.backlog_milestone else ""
        if selector or parent:
            targets.append(ReadingTarget(scope.id, scope.campaign_id, scope.repo_owner, scope.repo_name, selector,
                                         parent))
    return targets


async def current_targets(db, scope_ids=None) -> list[ReadingTarget]:
    """What each scope selects as the records are now."""
    from app.services.agent_team_campaign_service import agent_team_campaign_service

    return targets_of(scope for scope in await agent_team_campaign_service._scopes(db)
                      if scope_ids is None or scope.id in scope_ids)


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
        return RawReading("too_large" if exc.reason == "bound exceeded" else "failed", refusal=exc.reason)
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


async def _lock_target(db, scope_id: int) -> None:
    """Hold until the commit every row that the scope's target comes from.

    SQLite has one writer, so one write holds them all. Elsewhere the team, its open campaign and the scope are locked,
    in the order that the other writers use: a campaign start takes the team first, and design review takes the
    campaign before the scope.
    """
    if db.get_bind().dialect.name == "sqlite":
        await db.execute(update(TeamGithubScope).where(TeamGithubScope.id == scope_id)
                         .values(id=TeamGithubScope.id).execution_options(synchronize_session=False))
        return
    preset_id = await db.scalar(select(TeamGithubScope.preset_id).where(TeamGithubScope.id == scope_id))
    for rows in (
        select(AgentTeamPreset.id).where(AgentTeamPreset.id == preset_id),
        select(Campaign.id).where(Campaign.preset_id == preset_id, Campaign.status.in_(campaigns.OPEN_STATUSES)),
        select(TeamGithubScope.id).where(TeamGithubScope.id == scope_id),
    ):
        await db.execute(rows.with_for_update())


async def store_result(db, target: ReadingTarget, result: ReadingResult, *, started_at: datetime) -> bool:
    """Store one attempt if the scope still selects its target. Commits. False when nothing was stored."""
    await _lock_target(db, target.scope_id)  # before the target is read again
    current = await current_targets(db, [target.scope_id])
    stored = False
    # The campaign is compared too: a new one may select what the team already selected without it.
    if current and (current[0].campaign_id, current[0].identity) == (target.campaign_id, target.identity):
        row = await db.scalar(select(CampaignBacklogReading).where(
            CampaignBacklogReading.scope_id == target.scope_id,
            CampaignBacklogReading.campaign_key == target.campaign_key,
        ).execution_options(populate_existing=True))
        if row is None:
            row = CampaignBacklogReading(scope_id=target.scope_id, campaign_key=target.campaign_key)
            db.add(row)
        if row.target != target.identity:
            row.target = target.identity
            row.issues = row.observed_at = row.attempted_at = None
        started = started_at.astimezone(timezone.utc).replace(tzinfo=None)
        # The complete observation and the last attempt are each ordered by their own start times.
        if result.outcome == "complete" and (row.observed_at is None or started > row.observed_at):
            row.issues = [asdict(issue) for issue in result.issues]
            row.observed_at = started
            stored = True
        if row.attempted_at is None or started > row.attempted_at:
            row.attempted_at, row.outcome, row.missing = started, result.outcome, result.missing
            stored = True
    await db.commit()
    return stored


def _stored_reading(row: CampaignBacklogReading) -> StoredReading:
    issues = None if row.issues is None else tuple(
        StoredIssue(**{**issue, "labels": tuple(issue["labels"])}) for issue in row.issues)
    observed_at = None if row.observed_at is None else row.observed_at.replace(tzinfo=timezone.utc)
    return StoredReading(row.target, issues, observed_at, row.attempted_at.replace(tzinfo=timezone.utc),
                         row.outcome, row.missing)


async def load_readings(db, targets) -> dict[tuple[int, int], StoredReading]:
    """The stored readings of exactly these targets, by (scope_id, campaign_key)."""
    wanted = {(target.scope_id, target.campaign_key): target.identity for target in targets}
    rows = await db.scalars(select(CampaignBacklogReading).where(
        CampaignBacklogReading.scope_id.in_({scope_id for scope_id, _ in wanted})
    ).execution_options(populate_existing=True))
    return {(row.scope_id, row.campaign_key): _stored_reading(row) for row in rows
            if wanted.get((row.scope_id, row.campaign_key)) == row.target}
