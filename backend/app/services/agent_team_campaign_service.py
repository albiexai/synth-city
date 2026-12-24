"""Read campaign counts without changing dispatch or approval authority."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re

from sqlalchemy import and_, select

from app.config import settings
from app.models.database import AgentTeamPreset, AgentTeamSlot, Campaign, FactoryContextKey, GithubWorkItem, TeamGithubScope
from app.models.factory_schemas import (
    CampaignAreaGroup, CampaignDecision, CampaignDispatchItem, CampaignDisposition, CampaignDoneItem, CampaignQueuedItem,
    CampaignUnderWayItem, TeamCampaignSummary,
)
from app.models.schemas import PlannedCampaignDecision
from app.services import campaign_progress_service as progress
from app.services import campaign_record_service as campaigns
from app.services.campaign_reading_service import load_readings, targets_of
from app.services import factory_audit_service as audit
from app.services.github_dispatch_priority import dispatch_order_key, effective_priority
from app.services.github_work_item_disposition_service import load_display_states
from app.services.work_item_states import is_done, needs_attention

_STALE_AFTER_INTERVALS = 3
_PARENT = re.compile(r"https://github\.com/([^/]+)/([^/]+)/issues/([1-9][0-9]*)\Z")
_STATE_PHRASES = {
    "dispatched": "building it",
    "verifying": "waiting for checks",
    "ready_for_review": "reviewing it",
    "awaiting_human_review": "waiting for you",
}
_DECISION_TEXT = {
    "review_pr": "Review the pull request.",
    "merge_pr": "Decide whether to merge the pull request.",
    "inspect_attempt": "Decide how to continue the work.",
    "inspect_checkpoint": "Decide how to recover the work.",
    "milestone_acceptance": "Decide whether to accept the milestone.",
    "pilot_decision": "Decide whether to continue the trial.",
    "scope_clarification": "Clarify the work scope.",
    "provide_evidence": "Provide the required evidence.",
}


@dataclass(frozen=True)
class BacklogIssue:
    state: str
    title: str
    labels: tuple[str, ...]
    state_reason: str | None = None
    milestone: str | None = None


@dataclass(frozen=True)
class BacklogObservation:
    # An empty tuple means a complete, empty backlog.
    issues: tuple[tuple[int, BacklogIssue], ...]
    observed_at: datetime


def _parent(url):
    match = _PARENT.fullmatch(url or "")
    return (match[1], match[2], int(match[3])) if match else None


def _branch(value):
    return value.removeprefix("origin/") if value else None


class AgentTeamCampaignService:
    def __init__(self, *, interval_seconds=None, wall_clock=None):
        self.interval_seconds = max(1, interval_seconds or settings.github_dispatch_interval_seconds)
        self.wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))

    async def stored_observations(self, db, scopes):
        """The reading job's last complete reading of each scope, in order. None when one is missing.

        A reading of any age counts (#2621). The summary marks an old one.
        """
        if not scopes:
            return None
        # From the rows that the caller checked: a second query could name what the scope selects later.
        targets = targets_of(scopes)
        readings = await load_readings(db, targets)
        found = [readings.get((target.scope_id, target.campaign_key)) for target in targets]
        if len(found) != len(scopes) or any(reading is None or reading.issues is None for reading in found):
            return None
        return [BacklogObservation(tuple(
            (issue.number, BacklogIssue(issue.state, issue.title, issue.labels, issue.state_reason, issue.milestone))
            for issue in reading.issues), reading.observed_at) for reading in found]

    @staticmethod
    def _observed_backlog(scopes, observations):
        return {(f"{scope.repo_owner}/{scope.repo_name}".lower(), number): issue
                for scope, observation in zip(scopes, observations, strict=True)
                for number, issue in observation.issues}

    async def campaign_backlog(self, db, campaign: Campaign, scope_id: int | None):
        """The active campaign's stored readings, when every selected scope has one."""
        scopes = await self._scopes(db, preset_id=campaign.preset_id, scope_id=scope_id)
        if not scopes or any((scope.campaign_id, scope.campaign_selector) != (campaign.id, campaign.selector)
                             for scope in scopes):
            return None
        observations = await self.stored_observations(db, scopes)
        if observations is None:
            return None
        backlog = self._observed_backlog(scopes, observations)
        for departure in await campaigns.departures(db, campaign):
            backlog.pop((departure.repo.lower(), departure.issue_number), None)
        return backlog

    async def _scopes(self, db, preset_id=None, scope_id=None):
        query = select(TeamGithubScope.id, TeamGithubScope.preset_id, TeamGithubScope.created_at,
            TeamGithubScope.repo_owner, TeamGithubScope.repo_name, TeamGithubScope.base_ref,
            AgentTeamPreset.parent_issue_url, AgentTeamPreset.backlog_milestone,
            Campaign.id.label("campaign_id"), Campaign.selector.label("campaign_selector")).join(
            AgentTeamPreset, AgentTeamPreset.id == TeamGithubScope.preset_id)
        query = query.outerjoin(FactoryContextKey, and_(FactoryContextKey.key_kind == "team",
            FactoryContextKey.numeric_id == AgentTeamPreset.id, FactoryContextKey.retired_at.is_(None)
        )).outerjoin(Campaign, and_(Campaign.team_context_key == FactoryContextKey.context_key,
            Campaign.status.in_(("active", "finishing"))))
        if preset_id is not None:
            query = query.where(TeamGithubScope.preset_id == preset_id)
        if scope_id is not None:
            query = query.where(TeamGithubScope.id == scope_id)
        return (await db.execute(query.order_by(TeamGithubScope.id))).all()

    async def summary(self, db, preset_id, human_actions=(), scope_id=None, provider=None):
        """The campaign counts. scope_id narrows them to one repository and provider to the work that an owner of
        that harness holds (#1142), as the Work page does; work without an owner has no harness and is not counted."""
        scopes = await self._scopes(db, preset_id=preset_id)
        owned = {scope.id for scope in scopes}
        roster = provider is None or await db.scalar(select(AgentTeamSlot.id).where(
            AgentTeamSlot.preset_id == preset_id, AgentTeamSlot.provider == provider).limit(1)) is not None
        if scope_id is not None:
            scopes = [scope for scope in scopes if scope.id == scope_id]
        # A team outside the filter has no campaign to show.
        matches = roster and (scope_id is None or scope_id in owned)
        if not matches:
            scopes = []
        by_scope = {scope.id: scope for scope in scopes}
        campaign_record = await self._campaign_record(db, preset_id) if matches else {}
        identity = (campaign_record.get("campaign_id"), campaign_record.get("selector"))
        observations = None
        if all((scope.campaign_id, scope.campaign_selector) == identity for scope in scopes):
            observations = await self.stored_observations(db, scopes)
        available = observations is not None
        observed_at = min(observation.observed_at for observation in observations) if available else None
        backlog: dict[progress.IssueKey, BacklogIssue] = {}
        if available:
            backlog = self._observed_backlog(scopes, observations)
            if scopes[0].campaign_id is not None:
                campaign = await db.get(Campaign, scopes[0].campaign_id)
                if campaign is not None:
                    for departure in await campaigns.departures(db, campaign):
                        backlog.pop((departure.repo.lower(), departure.issue_number), None)
        rows = await self._work_rows(db, preset_id, scope_id, provider) if scopes else []
        # Dispatch watches the scope, while campaign counts may watch only a
        # milestone. Keep the complete pending queue independent of those counts.
        displays = await load_display_states(db, rows)
        positions, dispatch_order = Counter(), []
        pending = sorted((row for row in rows if row.dispatch_status == "pending" and row.id not in displays),
                         key=lambda row: (row.scope_id, *dispatch_order_key(row)))
        for row in pending:
            scope = by_scope[row.scope_id]
            positions[row.scope_id] += 1
            dispatch_order.append(CampaignDispatchItem(title=row.issue_title,
                scope_id=row.scope_id, repository=f"{scope.repo_owner}/{scope.repo_name}",
                issue_number=row.issue_number, priority=effective_priority(row.dispatch_priority),
                dispatch_position=positions[row.scope_id]))
        work = {}
        for row in rows:
            scope = by_scope[row.scope_id]
            key = (f"{scope.repo_owner}/{scope.repo_name}".lower(), row.issue_number)
            parent = _parent(scope.parent_issue_url)
            if parent and (f"{parent[0]}/{parent[1]}".lower(), parent[2]) == key:
                continue
            if not available or key in backlog:
                work[key] = row
        states = ({key: issue.state for key, issue in backlog.items() if provider is None or key in work}
                  if available else dict.fromkeys(work, "open"))
        recorded: dict[progress.IssueKey, datetime] = {}
        done_work: dict[progress.IssueKey, datetime] = {}
        unplaced_delivery = False
        team_key = await audit.current_context_key(db, "team", preset_id) if scopes else None
        if team_key is None:
            known_done = {key for key, row in work.items() if is_done(row.dispatch_status)}
        else:
            repositories = {f"{scope.repo_owner}/{scope.repo_name}".lower() for scope in scopes}
            recorded, done_work, unplaced_delivery = await progress.delivery_evidence(db, team_key, states, repositories)
            known_done = set(done_work)
        delivered = recorded.keys() | known_done
        counts = progress.classify_progress(states, delivered,
            state_reasons={key: issue.state_reason for key, issue in backlog.items()},
            unplaced_delivery=available and unplaced_delivery)
        done: list[tuple[datetime | None, int, str]] = []
        under_way, queued, dispositions = [], [], []
        other_branch = attention = 0
        for key in counts.done:
            row = work.get(key)
            if row is None:
                at = recorded.get(key) or done_work.get(key)
                done.append((at, key[1], backlog[key].title))
                continue
            scope = by_scope[row.scope_id]
            done.append((row.auto_merged_at or recorded.get(key), row.id, row.issue_title))
            merged_base = _branch(row.dispatch_base_ref)
            if row.dispatch_status == "merged" and merged_base is not None and merged_base != _branch(scope.base_ref):
                other_branch += 1
        for key, row in work.items():
            if key not in counts.remaining:
                continue
            scope = by_scope[row.scope_id]
            if row.id in displays:
                dispositions.append(CampaignDisposition(title=row.issue_title, scope_id=row.scope_id,
                    repository=f"{scope.repo_owner}/{scope.repo_name}", issue_number=row.issue_number,
                    display_state=displays[row.id]))
            elif needs_attention(row.dispatch_status):
                # Escalated or failed: someone must act, so it is never under way (#1129), as on the tiles.
                attention += 1
            elif row.dispatch_status in _STATE_PHRASES:
                under_way.append(CampaignUnderWayItem(title=row.issue_title,
                    owner_short_name=row.display_name.split()[0] if row.display_name and row.display_name.split() else None,
                    state_phrase=_STATE_PHRASES[row.dispatch_status]))
            elif row.dispatch_status == "pending":
                queued.append(CampaignQueuedItem(title=row.issue_title))
        done.sort(key=lambda row: (row[0] or datetime.min, row[1], row[2]), reverse=True)
        groups = Counter()
        if available and provider is None:
            slot_labels = (await db.scalars(select(AgentTeamSlot.area_labels).where(
                AgentTeamSlot.preset_id == preset_id).order_by(AgentTeamSlot.position, AgentTeamSlot.id))).all()
            areas = list(dict.fromkeys(label for labels in slot_labels for label in (labels or []) if isinstance(label, str)))
            for key in counts.remaining - work.keys():
                groups[next((area for area in areas if area in backlog[key].labels), "Other")] += 1
        decisions = await self._decisions(db, preset_id, human_actions, matches)
        return TeamCampaignSummary(backlog_state="available" if available else "backlog unavailable",
            backlog_observed_at=observed_at,
            backlog_stale=observed_at is not None
                and observed_at + timedelta(seconds=_STALE_AFTER_INTERVALS * self.interval_seconds) < self.wall_clock(),
            done_count=len(done), in_scope_count=len(counts.in_scope) if available and not counts.uncertain else None,
            closed_without_delivery_count=len(counts.closed_without_delivery) if available else None,
            done_on_other_branch_count=other_branch,
            latest_done=[CampaignDoneItem(title=title, merged_at=at) for at, _, title in done[:3]],
            under_way_count=len(under_way), under_way=under_way, attention_count=attention, queued_count=len(queued), queued=queued,
            dispatch_order=dispatch_order, dispositions=dispositions,
            not_started_count=sum(groups.values()) if available else None,
            not_started_groups=[CampaignAreaGroup(area=area, count=count) for area, count in sorted(groups.items())],
            decisions_ahead=decisions, **campaign_record)

    @staticmethod
    async def _work_rows(db, preset_id, scope_id, provider):
        query = select(GithubWorkItem.id, GithubWorkItem.scope_id,
            GithubWorkItem.issue_number, GithubWorkItem.issue_title, GithubWorkItem.dispatch_status,
            GithubWorkItem.dispatch_priority, GithubWorkItem.attention_disposition, GithubWorkItem.milestone_replaced_at,
            GithubWorkItem.dispatch_base_ref, GithubWorkItem.auto_merged_at, AgentTeamSlot.display_name
        ).join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id
        ).outerjoin(AgentTeamSlot, AgentTeamSlot.id == GithubWorkItem.owner_slot_id
        ).where(TeamGithubScope.preset_id == preset_id)
        if scope_id is not None:
            query = query.where(GithubWorkItem.scope_id == scope_id)
        if provider is not None:
            query = query.where(AgentTeamSlot.provider == provider)
        return (await db.execute(query.order_by(GithubWorkItem.id))).all()

    @staticmethod
    async def _decisions(db, preset_id, human_actions, matches):
        decisions = []
        for action in human_actions:
            if (action.assessment_current and action.state in {"requested", "context_pending"}
                    and action.kind in _DECISION_TEXT):
                text = "Complete the action details." if action.state == "context_pending" else _DECISION_TEXT[action.kind]
                decision = CampaignDecision(text=text, state="now")
                if decision not in decisions:
                    decisions.append(decision)
        if not matches:
            return decisions
        planned = await db.scalar(select(AgentTeamPreset.planned_decisions).where(AgentTeamPreset.id == preset_id))
        for value in planned or []:
            # Legacy or manually damaged data cannot insert raw objects into the response.
            try:
                decision = PlannedCampaignDecision.model_validate(value)
            except ValueError:
                continue
            decisions.append(CampaignDecision(text=decision.text, state=decision.state))
        return decisions

    @staticmethod
    async def _campaign_record(db, preset_id):
        """Read the open campaign's identity and status, and count finishes in the current team lifetime."""
        from app.services.agent_team_supervisor_service import active_team_key_subquery

        # Read the lifetime key with the team so a reused preset ID cannot expose an earlier team's campaigns.
        rows = (await db.execute(select(Campaign.id, Campaign.selector, Campaign.status).select_from(AgentTeamPreset)
            .join(Campaign, Campaign.team_context_key == active_team_key_subquery())
            .where(AgentTeamPreset.id == preset_id))).all()
        current = next((row for row in rows if row.status in campaigns.OPEN_STATUSES), None)
        finished_count = sum(row.status == "finished" for row in rows)
        result = {
            "campaign_status": "finished" if finished_count else None,
            "finished_campaign_count": finished_count,
        }
        if current is not None:
            result.update(campaign_id=current.id, selector=current.selector, campaign_status=current.status)
        return result


agent_team_campaign_service = AgentTeamCampaignService()
