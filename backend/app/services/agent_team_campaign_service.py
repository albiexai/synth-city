"""Read campaign counts without changing dispatch or approval authority."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from typing import get_args

from sqlalchemy import and_, select

from app.config import settings
from app.models.database import AgentTeamPreset, AgentTeamSlot, Campaign, FactoryContextKey, GithubWorkItem, TeamGithubScope
from app.models.factory_schemas import (
    CampaignAreaGroup, CampaignBacklogRepository, CampaignCounts, CampaignDecision, CampaignDelivery,
    CampaignDispatchItem, CampaignDisposition, CampaignDoneItem, CampaignHourlyDeliveries, CampaignQueuedItem,
    CampaignStartDeliveries, CampaignUnderWayItem, TeamCampaignSummary,
)
from app.models.schemas import PlannedCampaignDecision
from app.services import campaign_membership, campaign_partition
from app.services import campaign_progress_service as progress
from app.services import campaign_record_service as campaigns
from app.services.campaign_reading_service import load_readings, targets_of
from app.services import factory_audit_service as audit
from app.services.github_dispatch_priority import dispatch_order_key, effective_priority
from app.services.github_work_item_disposition_service import load_display_states, pending_dispatch_allowed
from app.services.other_factory_label_service import issues_elsewhere
from app.services.work_item_states import disposition_kind, is_done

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


def _parent(url):
    match = _PARENT.fullmatch(url or "")
    return (match[1], match[2], int(match[3])) if match else None


def _branch(value):
    return value.removeprefix("origin/") if value else None


def _repository(scope):
    return f"{scope.repo_owner}/{scope.repo_name}".lower()


def _backlog(scopes, readings):
    """The issues of each repository that has a stored reading."""
    return {(_repository(scope), issue.number): BacklogIssue(
                issue.state, issue.title, issue.labels, issue.state_reason, issue.milestone)
            for scope in scopes if scope.id in readings for issue in readings[scope.id].issues}


def _note(scopes, readings, complete):
    """Why the count is not the whole truth, or None. ``readings`` are the ended attempts by scope id."""
    # A parent issue selects a milestone only in its own repository.
    if not any(target.selector or target.parent[0] == f"{target.owner}/{target.repo}".lower()
               for target in targets_of(scopes)):
        return "no_scope"
    outcomes = {reading.outcome for reading in readings.values()}
    for outcome in ("not_found", "too_large"):
        if outcome in outcomes:
            return outcome
    if not complete:
        return "failed" if "failed" in outcomes else "reading"
    return "partial" if len(complete) < len(scopes) else None


def _deliveries(delivered, started, now):
    """The three delivery fields (#2869). ``delivered`` has (time, issue key, pull, title) once for each issue of
    done_count; time and pull are None when no merge time is known."""
    times = [at for at, *_ in delivered if at is not None]
    unknown = len(times) < len(delivered)
    until = now.replace(minute=0, second=0, microsecond=0)
    hour = timedelta(hours=1)
    hours = [until - back * hour for back in range(12, 0, -1)]
    if started is not None:
        hours = [begin for begin in hours if begin + hour > started]
        times = [at for at in times if at >= started]
    newest = sorted(delivered, key=lambda row: (row[0] or datetime.min, row[1]), reverse=True)[:20]
    fields = {
        "delivered_recent": [CampaignDelivery(issue_number=key[1], title=title, pull_number=pull, merged_at=at)
                             for at, key, pull, title in newest],
        "delivered_per_hour": CampaignHourlyDeliveries(until=until, incomplete=unknown,
            counts=[sum(begin <= at < begin + hour for at in times) for begin in hours]),
    }
    if started is not None:
        fields["delivered_since_start"] = CampaignStartDeliveries(count=len(times), incomplete=unknown)
    return fields


class AgentTeamCampaignService:
    def __init__(self, *, interval_seconds=None, wall_clock=None):
        self.interval_seconds = max(1, interval_seconds or settings.github_dispatch_interval_seconds)
        self.wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))

    async def stored_observations(self, db, scopes):
        """The reading job's last attempt for each scope that has one, by scope id.

        A reading of any age counts (#2621). The summary marks an old one.
        """
        # From the rows that the caller checked: a second query could name what the scope selects later.
        targets = targets_of(scopes)
        readings = await load_readings(db, targets)
        return {target.scope_id: readings[target.scope_id, target.campaign_key]
                for target in targets if (target.scope_id, target.campaign_key) in readings}

    async def _departed(self, db, campaign: Campaign, scopes, readings):
        """The issues that left the campaign and that no reading brings back (DP-C3a)."""
        departures = await campaigns.departures(db, campaign)
        if not departures:
            return set()
        now = self.wall_clock()
        # All of the team's work: a filter must not change what the campaign contains.
        admissions = [((_repository(row), row.issue_number), row.id, row.created_at)
                      for row in await self._work_rows(db, campaign.preset_id, None, None)]
        departed = set(campaign_membership.latest_departures(departures, now))
        by_milestone = campaigns.parse_selector(campaign.selector).kind == "milestone"
        for scope in scopes:
            reading = readings.get(scope.id)
            if reading is not None:
                departed -= campaign_membership.membership(
                    departures, admissions, {_repository(scope): {issue.number for issue in reading.issues}},
                    observed_at=reading.observed_at, cutoff=now, by_milestone=by_milestone).returned
        return departed

    async def campaign_backlog(self, db, campaign: Campaign, scope_id: int | None):
        """The active campaign's stored readings, when every selected scope has one."""
        scopes = await self._scopes(db, preset_id=campaign.preset_id, scope_id=scope_id)
        if not scopes or any((scope.campaign_id, scope.campaign_selector) != (campaign.id, campaign.selector)
                             for scope in scopes):
            return None
        readings = await self.stored_observations(db, scopes)
        if any(scope.id not in readings or readings[scope.id].issues is None for scope in scopes):
            return None
        backlog = _backlog(scopes, readings)
        for key in await self._departed(db, campaign, scopes, readings):
            backlog.pop(key, None)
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
        attempts = {}
        if all((scope.campaign_id, scope.campaign_selector) == identity for scope in scopes):
            attempts = await self.stored_observations(db, scopes)
        complete = {scope_id: reading for scope_id, reading in attempts.items() if reading.issues is not None}
        read_repositories = {_repository(scope) for scope in scopes if scope.id in complete}
        # One unread repository makes the total unknown; what the others hold is still counted.
        available = bool(scopes) and all(scope.id in complete for scope in scopes)
        observed_at = min((reading.observed_at for reading in complete.values()), default=None)
        backlog = _backlog(scopes, complete)
        departed, started = set(), None
        if scopes and scopes[0].campaign_id is not None:
            campaign = await db.get(Campaign, scopes[0].campaign_id)
            if campaign is not None:
                started = campaign.started_at
                departed = await self._departed(db, campaign, scopes, complete)
                for key in departed:
                    backlog.pop(key, None)
        rows = await self._work_rows(db, preset_id, scope_id, provider) if scopes else []
        # Dispatch watches the scope, while campaign counts may watch only a
        # milestone. Keep the complete pending queue independent of those counts.
        displays = await load_display_states(db, rows)
        positions, dispatch_order = Counter(), []
        free = set(await db.scalars(select(GithubWorkItem.id).where(
            GithubWorkItem.id.in_([row.id for row in rows if row.dispatch_status == "pending"]),
            pending_dispatch_allowed())))
        pending = sorted((row for row in rows if row.id in free),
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
            key = (_repository(scope), row.issue_number)
            parent = _parent(scope.parent_issue_url)
            if parent and (f"{parent[0]}/{parent[1]}".lower(), parent[2]) == key or key in departed:
                continue
            if key[0] not in read_repositories or key in backlog:
                work.setdefault(key, []).append(row)
        issues = {key: issue for key, issue in backlog.items() if provider is None or key in work}
        for key in work:  # a repository without a reading: only its work is known
            issues.setdefault(key, BacklogIssue("open", "", ()))
        recorded: dict[progress.IssueKey, datetime] = {}
        done_work: dict[progress.IssueKey, datetime] = {}
        unplaced_delivery = False
        known: dict[progress.IssueKey, tuple[datetime, int | None]] = {}
        team_key = await audit.current_context_key(db, "team", preset_id) if scopes else None
        if team_key is None:
            known_done = {key for key, held in work.items() if is_done(held[-1].dispatch_status)}
        else:
            repositories = {_repository(scope) for scope in scopes}
            recorded, done_work, unplaced_delivery = await progress.delivery_evidence(
                db, team_key, issues, repositories, known=known)
            known_done = set(done_work)
        elsewhere = await issues_elsewhere(
            db, preset_id, {key: issue.labels for key, issue in issues.items()})
        grouped = campaign_partition.partition(
            issues, [(key, row) for key, held in work.items() for row in held],
            recorded.keys() | known_done, unplaced_delivery=unplaced_delivery, elsewhere=elsewhere)
        members = Counter(grouped.groups.values())
        done: list[tuple[datetime | None, int, str]] = []
        delivered: list[tuple[datetime | None, progress.IssueKey, int | None, str]] = []
        under_way, queued, dispositions = [], [], []
        other_branch = 0
        for key, group in grouped.groups.items():
            if group != "done":
                continue
            for row in work.get(key, ()):
                if row.auto_merged_at:
                    progress.keep_latest(known, key, row.auto_merged_at, row.pr_number)
            at, pull = known.get(key, (None, None))
            delivered.append((at, key, pull, work[key][-1].issue_title if key in work else backlog[key].title))
            if key not in work:
                at = recorded.get(key) or done_work.get(key)
                done.append((at, key[1], backlog[key].title))
                continue
            row = work[key][-1]
            scope = by_scope[row.scope_id]
            done.append((row.auto_merged_at or recorded.get(key), row.id, row.issue_title))
            merged_base = _branch(row.dispatch_base_ref)
            if row.dispatch_status == "merged" and merged_base is not None and merged_base != _branch(scope.base_ref):
                other_branch += 1
        for key, held in work.items():
            group = grouped.groups.get(key)
            current = [row for row in held if row.milestone_replaced_at is None]
            if group == "under_way":
                row = [row for row in current if row.dispatch_status in _STATE_PHRASES
                       and not disposition_kind(row.dispatch_status, row.attention_disposition)][-1]
                under_way.append(CampaignUnderWayItem(title=row.issue_title,
                    owner_short_name=row.display_name.split()[0] if row.display_name and row.display_name.split() else None,
                    state_phrase=_STATE_PHRASES[row.dispatch_status]))
            elif group == "held_or_queued":
                marked = [row for row in current if row.id in displays]
                if marked:
                    row = marked[-1]
                    scope = by_scope[row.scope_id]
                    dispositions.append(CampaignDisposition(title=row.issue_title, scope_id=row.scope_id,
                        repository=f"{scope.repo_owner}/{scope.repo_name}", issue_number=row.issue_number,
                        display_state=displays[row.id]))
                else:
                    queued.append(CampaignQueuedItem(title=current[-1].issue_title))
        done.sort(key=lambda row: (row[0] or datetime.min, row[1], row[2]), reverse=True)
        not_started = [key for key, group in grouped.groups.items() if group == "not_started"]
        groups = Counter()
        if available and provider is None:
            slot_labels = (await db.scalars(select(AgentTeamSlot.area_labels).where(
                AgentTeamSlot.preset_id == preset_id).order_by(AgentTeamSlot.position, AgentTeamSlot.id))).all()
            areas = list(dict.fromkeys(label for labels in slot_labels for label in (labels or []) if isinstance(label, str)))
            for key in not_started:
                groups[next((area for area in areas if area in backlog[key].labels), "Other")] += 1
        counts = None
        if read_repositories:
            known = Counter(group for key, group in grouped.groups.items() if key[0] in read_repositories)
            counts = CampaignCounts(total=known.total(),
                                    with_another_factory=sum(key[0] in read_repositories for key in grouped.elsewhere),
                                    **{group: known[group] for group in get_args(campaign_partition.Group)})

        def stale(at):
            return at is not None and at + timedelta(seconds=_STALE_AFTER_INTERVALS * self.interval_seconds) < self.wall_clock()

        repositories = []
        for scope in scopes:
            attempt, reading = attempts.get(scope.id), complete.get(scope.id)
            state = attempt.outcome if attempt and attempt.outcome in ("not_found", "too_large") else (
                "read" if reading else "unread")
            repositories.append(CampaignBacklogRepository(
                scope_id=scope.id, repository=f"{scope.repo_owner}/{scope.repo_name}", state=state,
                missing=attempt.missing if attempt else None,
                observed_at=reading.observed_at if reading else None, stale=stale(reading and reading.observed_at)))
        decisions = await self._decisions(db, preset_id, human_actions, matches)
        deliveries = _deliveries(delivered, started, progress.naive_utc(self.wall_clock())) if scopes else {}
        return TeamCampaignSummary(backlog_state="available" if available else "backlog unavailable",
            backlog_observed_at=observed_at, backlog_stale=stale(observed_at),
            counts=counts, backlog_note=_note(scopes, attempts, complete) if matches else None,
            backlog_repositories=repositories, uncertain_closed_count=len(grouped.uncertain),
            done_count=len(done), in_scope_count=grouped.total if available else None,
            closed_without_delivery_count=len(grouped.closed_without_delivery) if available else None,
            done_on_other_branch_count=other_branch,
            latest_done=[CampaignDoneItem(title=title, merged_at=at) for at, _, title in done[:3]],
            under_way_count=len(under_way), under_way=under_way, attention_count=members["attention"],
            queued_count=members["held_or_queued"], queued=queued,
            dispatch_order=dispatch_order, dispositions=dispositions,
            not_started_count=len(not_started) if available else None,
            not_started_groups=[CampaignAreaGroup(area=area, count=count) for area, count in sorted(groups.items())],
            decisions_ahead=decisions, **deliveries, **campaign_record)

    @staticmethod
    async def _work_rows(db, preset_id, scope_id, provider):
        query = select(GithubWorkItem.id, GithubWorkItem.scope_id,
            GithubWorkItem.issue_number, GithubWorkItem.issue_title, GithubWorkItem.dispatch_status,
            GithubWorkItem.dispatch_priority, GithubWorkItem.attention_disposition, GithubWorkItem.milestone_replaced_at,
            GithubWorkItem.dispatch_base_ref, GithubWorkItem.auto_merged_at, GithubWorkItem.pr_number,
            AgentTeamSlot.display_name,
            GithubWorkItem.created_at, TeamGithubScope.repo_owner, TeamGithubScope.repo_name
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
