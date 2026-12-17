"""Read campaign counts without changing dispatch or approval authority."""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import re
import time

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
from app.services import factory_audit_service as audit
from app.services.github_client import GithubCampaignPaginationError
from app.services.github_dispatch_priority import dispatch_order_key, effective_priority
from app.services.github_work_item_disposition_service import load_display_states
from app.services.work_item_states import is_done, needs_attention

logger = logging.getLogger(__name__)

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
    read_at: float
    # None means unavailable. An empty tuple means a complete, empty backlog.
    issues: tuple[tuple[int, BacklogIssue], ...] | None
    observed_at: datetime | None


def _parent(url):
    match = _PARENT.fullmatch(url or "")
    return (match[1], match[2], int(match[3])) if match else None


def _branch(value):
    return value.removeprefix("origin/") if value else None


class AgentTeamCampaignService:
    def __init__(self, *, interval_seconds=None, clock=time.monotonic, wall_clock=None):
        self.interval_seconds = max(1, interval_seconds or settings.github_dispatch_interval_seconds)
        self.clock = clock
        self.wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))
        self._cache: dict[tuple, BacklogObservation] = {}
        self._logged_pagination_refusals: set[int] = set()

    def _expires_at(self, observation: BacklogObservation) -> float:
        # A failed first read delays the next attempt for one interval.
        intervals = 1 if observation.issues is None else 3
        return observation.read_at + intervals * self.interval_seconds

    def _fresh_observations(self, scopes, now):
        observations = [self._cache.get(self._key(scope)) for scope in scopes]
        if observations and all(row is not None and row.issues is not None and self._expires_at(row) > now
                                for row in observations):
            return observations
        return None

    @staticmethod
    def _observed_backlog(scopes, observations):
        return {(f"{scope.repo_owner}/{scope.repo_name}".lower(), number): issue
                for scope, observation in zip(scopes, observations, strict=True)
                for number, issue in observation.issues}

    async def campaign_backlog(self, db, campaign: Campaign, scope_id: int | None):
        """Reuse the active campaign observation when Work can read every selected scope."""
        scopes = await self._scopes(db, preset_id=campaign.preset_id, scope_id=scope_id)
        if not scopes or any((scope.campaign_id, scope.campaign_selector) != (campaign.id, campaign.selector)
                             for scope in scopes):
            return None
        observations = self._fresh_observations(scopes, self.clock())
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

    @staticmethod
    def _key(scope):
        return (scope.id, scope.preset_id, scope.created_at, scope.repo_owner, scope.repo_name,
                scope.parent_issue_url, scope.backlog_milestone, scope.campaign_id, scope.campaign_selector)

    async def _read_backlog(self, scope, client):
        owner, repo = scope.repo_owner, scope.repo_name
        parent = _parent(scope.parent_issue_url)
        selector = campaigns.parse_selector(scope.campaign_selector) if scope.campaign_selector else None
        if selector is not None and selector.kind == "label":
            issues = await client.list_label_issues(owner, repo, selector.value)
        else:
            milestone = selector.value if selector is not None else scope.backlog_milestone
            issues = await self._milestone_backlog(scope, client, parent, milestone)
            if issues is None:
                return None
        observed = {}
        parent_number = parent[2] if parent and (parent[0].lower(), parent[1].lower()) == (owner.lower(), repo.lower()) else None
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
            title = issue.get("title")
            state_reason = issue.get("state_reason")
            value = BacklogIssue(state, title if isinstance(title, str) else f"#{number}",
                                 tuple(sorted({label["name"] for label in labels})),
                                 state_reason if isinstance(state_reason, str) else None,
                                 campaigns.milestone_title(issue))
            if number in observed and observed[number] != value:
                return None
            observed[number] = value
        return tuple(sorted(observed.items()))

    @staticmethod
    async def _milestone_backlog(scope, client, parent, selector):
        owner, repo = scope.repo_owner, scope.repo_name
        if selector:
            milestones = await client.list_milestones(owner, repo)
            matches = [m for m in milestones if m.get("title") == selector]
            if len(matches) != 1:
                return None
            milestone = matches[0].get("number")
        elif parent and (parent[0].lower(), parent[1].lower()) == (owner.lower(), repo.lower()):
            issue = await client.get_issue(owner, repo, parent[2])
            milestone_data = issue.get("milestone") if issue else None
            milestone = milestone_data.get("number") if isinstance(milestone_data, dict) else None
        else:
            return None
        if type(milestone) is not int or milestone <= 0:
            return None
        return await client.list_milestone_issues(owner, repo, milestone)

    async def refresh_scope(self, db, scope, client):
        """Use the existing poll client. Keep this read outside dispatch decisions."""
        scope_id = scope.id
        rows = await self._scopes(db, scope_id=scope_id)
        if not rows:
            return
        captured = rows[0]
        # #1243: a team recorded at the upgrade gets its campaign once, through this poll's client. It runs in its own
        # session (V1 review 6078808159), so its commits and rollbacks never expire what the caller loaded. A failure
        # stays pending for a later poll and never stops the backlog read.
        from sqlalchemy.ext.asyncio import AsyncSession

        from app.services import campaign_upgrade_service

        try:
            async with AsyncSession(db.bind, expire_on_commit=False) as own:
                await campaign_upgrade_service.resolve_pending(own, captured.preset_id, client)
        except Exception:  # noqa: BLE001  (the backlog read must run whatever happens here)
            logger.info("Upgrade campaign unresolved for team %s", captured.preset_id)
        key, started = self._key(captured), self.clock()
        cached = self._cache.get(key)
        if cached and cached.read_at + self.interval_seconds > started:
            return
        observed_at = self.wall_clock()
        refusal = None
        try:
            issues = await asyncio.wait_for(self._read_backlog(captured, client), timeout=8)
        except GithubCampaignPaginationError as exc:
            refusal = exc.reason
            issues = None
        except Exception:
            # Never expose credential-bearing request objects or raw GitHub errors.
            issues = None
        fresh = await self._scopes(db, scope_id=scope_id)
        if not fresh or self._key(fresh[0]) != key:
            return
        if refusal is not None and scope_id not in self._logged_pagination_refusals:
            self._logged_pagination_refusals.add(scope_id)
            logger.warning("GitHub campaign pagination refused for scope %s: %s", scope_id, refusal)
        now = self.clock()
        latest = self._cache.get(key)
        if latest is not None:
            if latest.read_at > started and (latest.issues is not None or issues is None):
                return
            if issues is None and latest.issues is not None and self._expires_at(latest) > now:
                return
        self._cache = {k: v for k, v in self._cache.items() if self._expires_at(v) > now}
        if key not in self._cache and len(self._cache) >= 1024:
            oldest = min(self._cache, key=lambda k: self._expires_at(self._cache[k]))
            self._cache.pop(oldest)
        self._cache[key] = BacklogObservation(started, issues, observed_at if issues is not None else None)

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
        now = self.clock()
        observations = None
        if all((scope.campaign_id, scope.campaign_selector) == identity for scope in scopes):
            observations = self._fresh_observations(scopes, now)
        available = observations is not None
        oldest_observation = min(observations, key=lambda observation: observation.read_at) if available else None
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
            backlog_observed_at=oldest_observation.observed_at if oldest_observation else None,
            backlog_stale=oldest_observation is not None and oldest_observation.read_at + self.interval_seconds < now,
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
