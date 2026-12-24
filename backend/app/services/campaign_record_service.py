"""#1242: the campaign record across a team's repositories (design §2).

A campaign belongs to one team lifetime and selects issues with ``label:<name>`` or ``milestone:<title>`` in every
repository the team watches, optionally excluding issues that carry one label.
Membership is read live from GitHub; #1219's deferrals and supersessions since the start take an issue out of it, with
their reason. A repository that can't be read leaves the membership incomplete, never empty. The Director can adjust
the start or correct the selector. Finishing and creation on upgrade live elsewhere.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
import re

import httpx
from sqlalchemy import and_, func, select, update
from sqlalchemy.exc import IntegrityError

from app.models.database import (
    AgentTeamPreset,
    Campaign,
    FactoryAuditEvent,
    FactoryContextKey,
    GithubWorkItem,
    TeamGithubScope,
)
from app.services import factory_audit_service as audit
from app.services.github_client import GithubClientResponseError

OPEN_STATUSES = ("active", "finishing")
_CLAUSE_BOUNDARY = re.compile(r"(?<=\s)(?=-(?:label|milestone)(?:[:\s]|$))")


class CampaignError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class CampaignMember:
    repo: str
    issue_number: int
    title: str
    state: str


@dataclass(frozen=True)
class CampaignIssueDetails:
    labels: tuple[str, ...] = ()
    milestone: str | None = None


def milestone_title(issue: dict) -> str | None:
    milestone = issue.get("milestone")
    title = milestone.get("title") if isinstance(milestone, dict) else None
    return title if isinstance(title, str) else None


@dataclass(frozen=True)
class CampaignDeparture:
    repo: str
    issue_number: int
    outcome: str  # "deferred" or "superseded"
    destination: str  # the target milestone, or the superseding PR
    reason: str | None
    at: datetime
    work_item_id: int | None = None


@dataclass(frozen=True)
class RepositoryCoverage:
    repo: str
    complete: bool
    reason: str | None = None  # why the repository's members are unknown


@dataclass
class CampaignMembership:
    members: list[CampaignMember] = field(default_factory=list)
    departures: list[CampaignDeparture] = field(default_factory=list)
    repositories: list[RepositoryCoverage] = field(default_factory=list)
    # Why no repository could be read at all, e.g. "team_retired": the campaign's team lifetime has ended.
    unavailable: str | None = None
    state_reasons: dict[tuple[str, int], str] = field(default_factory=dict)
    departures_matching_selector: dict[tuple[str, int], CampaignMember] = field(default_factory=dict)
    issue_details: dict[tuple[str, int], CampaignIssueDetails] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return self.unavailable is None and all(repository.complete for repository in self.repositories)


@dataclass(frozen=True)
class CampaignSelector:
    kind: str
    value: str
    excluded_label: str | None = None

    def excludes(self, labels: list[dict]) -> bool:
        excluded = self.excluded_label
        return excluded is not None and any(  # GitHub ignores the case of a label's name
            label["name"].casefold() == excluded.casefold() for label in labels)


def parse_selector(selector: str) -> CampaignSelector:
    """Parse a base selector and at most one label exclusion."""
    if not isinstance(selector, str):
        raise CampaignError("campaign_selector_invalid")
    base, *clauses = _CLAUSE_BOUNDARY.split(selector, maxsplit=2)
    kind, _, value = (base.rstrip() if clauses else base).partition(":")
    if kind not in {"label", "milestone"} or not value.strip() or len(clauses) > 1:
        raise CampaignError("campaign_selector_invalid")
    if not clauses:
        return CampaignSelector(kind, value)
    prefix, _, excluded_label = clauses[0].partition(":")
    if prefix != "-label" or not excluded_label.strip():
        raise CampaignError("campaign_selector_invalid")
    return CampaignSelector(kind, value, excluded_label)


async def current(db, preset_id: int) -> Campaign | None:
    """The team's active or finishing campaign in its current lifetime, or none."""
    key = await audit.current_context_key(db, "team", preset_id)
    if key is None:
        return None
    return await db.scalar(select(Campaign).where(
        Campaign.team_context_key == key, Campaign.status.in_(OPEN_STATUSES)))


async def start(db, preset_id: int, selector: str, *, started_at: datetime, actor: dict) -> Campaign:
    """Start the team's campaign. A second active or finishing one is refused (the database refuses it too)."""
    parse_selector(selector)
    try:
        async with db.begin_nested():
            # Lock the existing preset before reading its lifetime and open campaign. A concurrent start or team
            # deletion must settle before we decide, including on SQLite where SELECT FOR UPDATE is unavailable.
            team = await db.execute(update(AgentTeamPreset).where(AgentTeamPreset.id == preset_id)
                                    .values(updated_at=AgentTeamPreset.updated_at))
            if team.rowcount != 1:
                raise CampaignError("campaign_team_not_found")
            if await current(db, preset_id) is not None:
                raise CampaignError("campaign_already_active")
            key = await audit.context_key_for(db, "team", preset_id)
            campaign = await insert(db, preset_id, key, selector, started_at=started_at, actor=actor,
                                    source="campaign_record_service.start")
    except IntegrityError:
        # The upgrade path also writes this table. The unique index protects against that concurrent writer.
        if await current(db, preset_id) is not None:
            raise CampaignError("campaign_already_active") from None
        raise
    await db.commit()
    await db.refresh(campaign)
    return campaign


async def start_selectors(db, team: AgentTeamPreset, client) -> list[str]:
    """Suggest the backlog milestone or the labels on the team's watched parent issue."""
    if team.backlog_milestone and team.backlog_milestone.strip():
        return [f"milestone:{team.backlog_milestone}"]
    from app.services.agent_team_campaign_service import _parent

    parent = _parent(team.parent_issue_url)
    if parent is None:
        return []
    owner, repo, number = parent
    watched = await db.scalar(select(TeamGithubScope.id).where(
        TeamGithubScope.preset_id == team.id, func.lower(TeamGithubScope.repo_owner) == owner.lower(),
        func.lower(TeamGithubScope.repo_name) == repo.lower()).limit(1))
    if watched is None:
        return []
    try:
        issue = await client.get_issue(owner, repo, number)
    except (GithubClientResponseError, httpx.HTTPError):
        return []
    labels = issue.get("labels") if issue else None
    if not isinstance(labels, list):
        return []
    names = {label["name"] for label in labels if isinstance(label, dict)
             and isinstance(label.get("name"), str) and label["name"].strip()}
    return [f"label:{name}" for name in sorted(names)]


async def _milestone_issues(client, owner: str, repo: str, title: str) -> tuple[list[dict], str | None]:
    matches = [milestone for milestone in await client.list_milestones(owner, repo) if milestone.get("title") == title]
    if len(matches) != 1:
        return [], "milestone_ambiguous" if matches else "milestone_not_found"
    return await client.list_milestone_issues(owner, repo, matches[0]["number"]), None


async def first_dispatch(db, team: AgentTeamPreset, client) -> tuple[datetime, str] | None:
    """Offer the first confirmed dispatch on the team's backlog milestone."""
    milestone = team.backlog_milestone
    if not milestone or not milestone.strip():
        return None
    team_key = await audit.current_context_key(db, "team", team.id)
    last_finish = await db.scalar(select(func.max(Campaign.finished_at)).where(
        Campaign.team_context_key == team_key, Campaign.status == "finished",
    ))
    # A retry changes the row's timestamp. The first applied dispatch from this
    # item's lifetime is durable, including when it precedes the last finish.
    first_audit = select(func.min(FactoryAuditEvent.occurred_at)).where(
        FactoryAuditEvent.item_context_key == FactoryContextKey.context_key,
        FactoryAuditEvent.team_context_key == team_key,
        FactoryAuditEvent.event_kind == "work_lifecycle",
        FactoryAuditEvent.action_outcome == "applied",
        FactoryAuditEvent.after_values["dispatch_status"].as_string() == "dispatched",
    ).scalar_subquery()
    dispatches = select(
        TeamGithubScope.repo_owner, TeamGithubScope.repo_name, GithubWorkItem.issue_number,
        func.coalesce(first_audit, GithubWorkItem.dispatched_at).label("started_at"),
        first_audit.is_not(None).label("from_audit"),
    ).select_from(GithubWorkItem).join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id).outerjoin(
        FactoryContextKey, and_(FactoryContextKey.key_kind == "item",
                                FactoryContextKey.numeric_id == GithubWorkItem.id,
                                FactoryContextKey.retired_at.is_(None)),
    ).where(TeamGithubScope.preset_id == team.id, GithubWorkItem.milestone_replaced_at.is_(None)).subquery()
    candidates = select(dispatches).where(dispatches.c.started_at <= datetime.now(UTC).replace(tzinfo=None))
    if last_finish is not None:
        candidates = candidates.where(dispatches.c.started_at > last_finish)
    candidates = candidates.order_by(dispatches.c.started_at, dispatches.c.repo_owner, dispatches.c.repo_name,
                                     dispatches.c.issue_number)

    members_by_repo: dict[tuple[str, str], set[int]] = {}
    for owner, repo, number, started_at, from_audit in await db.execute(candidates):
        repository = (owner, repo)
        if repository not in members_by_repo:
            try:
                issues, reason = await _milestone_issues(client, owner, repo, milestone)
            except (GithubClientResponseError, httpx.HTTPError):
                return None
            if reason == "milestone_ambiguous":
                return None
            members_by_repo[repository] = {issue["number"] for issue in issues}
        if number in members_by_repo[repository]:
            return started_at, "dispatch_audit" if from_audit else "work_item"
    return None


async def insert(db, preset_id: int, key: str, selector: str, *, started_at: datetime, actor: dict,
                 source: str) -> Campaign:
    """Add (never commit) an active campaign and its start event; the open-campaign index refuses a second one."""
    campaign = Campaign(team_context_key=key, preset_id=preset_id, selector=selector, status="active",
                        started_at=audit._naive(started_at))
    db.add(campaign)
    await db.flush()
    await audit.record_event(
        db, event_kind="campaign_started", source=source, occurred_at=datetime.now(UTC),
        actor=actor, team_preset_id=preset_id, team_context_key=key, after_values={"status": "active"},
        action_outcome="applied",
        sanitized_reason=f"campaign started at {campaign.started_at.isoformat()}Z for {selector}",
        operation_id=f"campaign_started:{campaign.id}", correlation_id=f"campaign:{campaign.id}")
    return campaign


async def adjust_start(db, preset_id: int, *, started_at: datetime, expected_started_at: datetime,
                       actor: dict) -> Campaign:
    """The Director's change of the start of the team's active campaign (design §2), with one audit event.

    A compare-and-set on the start the Director saw, the current team lifetime and the ``active`` status: a stale
    view, a concurrent change or a campaign that began finishing changes nothing.
    """
    new, expected = audit._naive(started_at), audit._naive(expected_started_at)
    if new > datetime.now(UTC).replace(tzinfo=None):
        raise CampaignError("campaign_start_in_future")
    campaign = await current(db, preset_id)
    if campaign is None:
        raise CampaignError("campaign_not_found")
    if campaign.status != "active":
        raise CampaignError("campaign_not_active")
    campaign_id, key = campaign.id, campaign.team_context_key
    # The team's lifetime is read in the update itself (V1 review 6078808159): a team retired, or its id reused,
    # after the lookup changes nothing.
    lifetime = select(FactoryContextKey.context_key).where(
        FactoryContextKey.key_kind == "team", FactoryContextKey.numeric_id == preset_id,
        FactoryContextKey.retired_at.is_(None)).scalar_subquery()
    result = await db.execute(update(Campaign).where(
        Campaign.id == campaign_id, Campaign.team_context_key == key, Campaign.team_context_key == lifetime,
        Campaign.status == "active", Campaign.started_at == expected,
    ).values(started_at=new).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        await db.rollback()
        if await audit.current_context_key(db, "team", preset_id) != key:
            raise CampaignError("campaign_not_found")
        raise CampaignError("campaign_start_changed")
    # Each applied change is its own event, numbered under the update's write lock: a start moved back and forth
    # keeps every change (V1 review 6078808159). The compare-and-set refuses a stale retry.
    sequence = await db.scalar(select(func.count(FactoryAuditEvent.id)).where(
        FactoryAuditEvent.event_kind == "campaign_start_adjusted",
        FactoryAuditEvent.correlation_id == f"campaign:{campaign_id}")) + 1
    await audit.record_event(
        db, event_kind="campaign_start_adjusted", source="campaign_record_service.adjust_start",
        occurred_at=datetime.now(UTC), actor=actor, team_preset_id=preset_id,
        team_context_key=key, action_outcome="applied",
        sanitized_reason=f"campaign start adjusted from {expected.isoformat()} to {new.isoformat()}",
        operation_id=f"campaign_start_adjusted:{campaign_id}:{sequence}", correlation_id=f"campaign:{campaign_id}")
    await db.commit()
    await db.refresh(campaign)
    return campaign


async def adjust_selector(
    db, campaign_id: int, *, selector: str, expected_selector: str, actor: dict,
) -> Campaign:
    """Correct an active campaign and audit the change in the same transaction."""
    parse_selector(selector)
    lifetime = select(FactoryContextKey.context_key).where(
        FactoryContextKey.key_kind == "team", FactoryContextKey.numeric_id == Campaign.preset_id,
        FactoryContextKey.retired_at.is_(None),
    ).correlate(Campaign).scalar_subquery()
    result = await db.execute(update(Campaign).where(
        Campaign.id == campaign_id, Campaign.team_context_key == lifetime, Campaign.status == "active",
        Campaign.selector == expected_selector,
    ).values(selector=selector).returning(Campaign).execution_options(populate_existing=True))
    campaign = result.scalar_one_or_none()
    if campaign is None:
        current_row = await db.scalar(select(Campaign).where(
            Campaign.id == campaign_id, Campaign.team_context_key == lifetime,
        ).execution_options(populate_existing=True))
        if current_row is None:
            raise CampaignError("campaign_not_found")
        if current_row.status != "active":
            raise CampaignError("campaign_not_active")
        raise CampaignError("campaign_selector_changed")
    if selector != expected_selector:
        await audit.record_event(
            db, event_kind="campaign_selector_adjusted", source="campaign_record_service.adjust_selector",
            occurred_at=datetime.now(UTC), actor=actor, team_preset_id=campaign.preset_id,
            team_context_key=campaign.team_context_key, action_outcome="applied",
            sanitized_reason=f"campaign selector changed from {expected_selector!r} to {selector!r}",
            correlation_id=f"campaign:{campaign_id}",
        )
    await db.commit()
    return campaign


async def members(db, campaign: Campaign, client) -> CampaignMembership:
    """The campaign's members in every repository its team watches, and the issues that left it."""
    from app.services.agent_team_campaign_service import _parent

    selector = parse_selector(campaign.selector)
    membership = CampaignMembership(departures=await departures(db, campaign))
    # Only the campaign's own team lifetime: a preset id reused by a new team never lends it its repositories. The
    # lifetime and its scopes come from one statement, one snapshot (V1 review 6073257579): a replacement landing
    # between two reads can't hand over its repositories.
    scopes = (await db.execute(select(TeamGithubScope, AgentTeamPreset.parent_issue_url)
        .join(AgentTeamPreset, AgentTeamPreset.id == TeamGithubScope.preset_id).join(FactoryContextKey, and_(
        FactoryContextKey.key_kind == "team", FactoryContextKey.numeric_id == TeamGithubScope.preset_id,
        FactoryContextKey.context_key == campaign.team_context_key, FactoryContextKey.retired_at.is_(None),
    )).where(TeamGithubScope.preset_id == campaign.preset_id)
        .order_by(TeamGithubScope.repo_owner, TeamGithubScope.repo_name))).all()
    if not scopes and await audit.current_context_key(db, "team", campaign.preset_id) != campaign.team_context_key:
        membership.unavailable = "team_retired"
        return membership
    departed = {(d.repo.lower(), d.issue_number) for d in membership.departures}
    for scope, parent_url in scopes:
        repo = f"{scope.repo_owner}/{scope.repo_name}"
        normalized_repo = repo.lower()
        parent = _parent(parent_url)
        parent_number = parent[2] if parent and f"{parent[0]}/{parent[1]}".lower() == normalized_repo else None
        try:
            if selector.kind == "label":
                issues = await client.list_label_issues(scope.repo_owner, scope.repo_name, selector.value)
            else:
                issues, reason = await _milestone_issues(client, scope.repo_owner, scope.repo_name, selector.value)
                if reason is not None:
                    membership.repositories.append(RepositoryCoverage(repo, False, reason))
                    continue
        except (GithubClientResponseError, httpx.HTTPError):
            membership.repositories.append(RepositoryCoverage(repo, False, "github_unreadable"))
            continue
        membership.repositories.append(RepositoryCoverage(repo, True))
        for issue in sorted(issues, key=lambda issue: issue["number"]):
            number = issue["number"]
            key = (normalized_repo, number)
            labels = issue.get("labels", [])
            if "pull_request" in issue or number == parent_number or selector.excludes(labels):
                continue
            member = CampaignMember(repo, number, issue["title"], issue["state"])
            if key in departed:
                membership.departures_matching_selector[key] = member
            else:
                membership.members.append(member)
                membership.issue_details[key] = CampaignIssueDetails(
                    tuple(sorted({label["name"] for label in labels})), milestone_title(issue))
            if isinstance(reason := issue.get("state_reason"), str):
                membership.state_reasons.setdefault(key, reason)
    return membership


async def departures(db, campaign: Campaign) -> list[CampaignDeparture]:
    """#1219's deferrals and supersessions of the team's issues while the campaign ran.

    Read from each event's own record (V1 review 6072435444): the team lifetime key and the repository and issue it
    named. Deleting the local work item, or reusing its id, changes nothing.
    """
    query = select(FactoryAuditEvent).where(
        FactoryAuditEvent.event_kind == "stopped_work_item_ended",
        FactoryAuditEvent.team_context_key == campaign.team_context_key,
        FactoryAuditEvent.occurred_at >= campaign.started_at)
    if campaign.finished_at is not None:
        query = query.where(FactoryAuditEvent.occurred_at <= campaign.finished_at)
    departures = []
    for event in (await db.scalars(query.order_by(FactoryAuditEvent.occurred_at, FactoryAuditEvent.id))).all():
        values, snapshot = event.after_values or {}, event.context_snapshot or {}
        owner, name, number = snapshot.get("repo_owner"), snapshot.get("repo_name"), snapshot.get("issue_number")
        if not (isinstance(owner, str) and isinstance(name, str) and isinstance(number, int)):
            continue
        outcome = values.get("outcome")
        if outcome == "deferred":
            destination = str(values.get("target_milestone") or "no milestone")
        elif outcome == "superseded":
            destination = f"PR #{values.get('superseding_pr_number')}"
        else:
            continue
        item_id = snapshot.get("original_item_id", event.item_id)
        departures.append(CampaignDeparture(f"{owner}/{name}", number, outcome, destination, event.sanitized_reason,
                                            event.occurred_at, item_id if type(item_id) is int else None))
    return departures
