"""Polling watcher for autonomous GitHub dispatch."""
from __future__ import annotations

import logging
import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import NamedTuple

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import (
    AgentTeamPreset,
    AgentTeamSlot,
    FactoryAuditEvent,
    GithubAttemptScopeRevision,
    GithubMilestoneWait,
    GithubWorkItem,
    GithubWorkspace,
    MailMessage,
    TeamGithubScope,
)
from app.models.schemas import GithubDesignReviewSettings
from app.services.campaign_record_service import milestone_title
from app.services.dependency_gate import DependencyGate
from app.services.github_client import GithubClient, GithubClientResponseError, github_client
from app.services.github_design_reference import observe_design_references
from app.services.github_dispatch_difficulty import difficulty_from_labels, observe_issue_difficulty
from app.services.github_dispatch_priority import priority_from_labels
from app.services.github_dispatch_service import github_dispatch_service
from app.services.github_work_item_disposition_service import deferral_facts
from app.services.campaign_upgrade_service import resolve_upgrade_campaign
from app.services.github_rate_limit_service import GithubRateLimited
from app.services.github_terminal_revision_service import TERMINAL_ITEMS
from app.services.github_withdrawal_service import withdraw_absent, written_since
from app.services.issue_links_service import IssueLinks
from app.services.operations_health_service import operations_health_service, record_uncovered_notice
from app.services.ready_list_service import ReadyList
from app.services.session_recovery import recover_session

_ACTIVE_STATUSES = ("dispatched", "verifying", "awaiting_human_review")
_RECOVERABLE_STATUSES = ("failed", "escalated")
# Kept separate from _ACTIVE_STATUSES: that tuple also drives label removal,
# which would turn failed items into retryable escalations behind the operator's back.
_CLOSED_ISSUE_RECONCILABLE_STATUSES = ("escalated", "failed")

logger = logging.getLogger(__name__)


def _parse_gh_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)


_WATCHER_SCHEDULER = "github_watcher"
_NOTIFICATION_SOURCE = "github_watcher_service.notify_blocker_merged"

# A30/T01: revision states that no longer continue an attempt.
_TERMINAL_REVISION_STATUSES = (
    "completed", "cancelled", "rejected", "exhausted", "expired", "superseded")

# A34: at most this many unresolved attempts are read per poll.
_PROVISIONAL_BATCH = 20
# #1238: at most this many merged pull requests are read for their facts per poll.
_PULL_FACTS_BATCH = 20
_ARTIFACT_PR = re.compile(r"^(.+)/pull/(\d+)$")
_ATTEMPT_KEY = re.compile(r"^item:(\d+):launch:(\d+|None):revision:(\d+|None)$")


def _attempt_identity(item: GithubWorkItem) -> tuple:
    """A30: the in-memory identity that a guarded terminal write rechecks."""
    return (item.id, item.dispatch_nonce, item.launch_id, item.active_scope_revision,
            item.pr_number, item.dispatch_head_ref)


async def _context_still_original(
    db: AsyncSession, item_id: int, state: dict, captured_scope: tuple
) -> bool:
    """T04/B4 F01: the work item row is the original lifetime, scope and repository.

    It reads only current committed rows. Called before and after the external
    read, and again after the fact insert while the writer is held.
    """
    from app.services import factory_audit_service as _audit

    row = (await db.execute(select(GithubWorkItem.scope_id).where(
        GithubWorkItem.id == item_id))).first()
    if row is None or row.scope_id != captured_scope[0]:
        return False
    scope_row = (await db.execute(select(
        TeamGithubScope.repo_owner, TeamGithubScope.repo_name,
    ).where(TeamGithubScope.id == row.scope_id))).first()
    if scope_row is None or (scope_row.repo_owner, scope_row.repo_name) != captured_scope[1:]:
        return False
    if await _audit.current_context_key(db, "item", item_id) != state["item_context_key"]:
        return False
    if state["scope_context_key"] is not None and await _audit.current_context_key(
            db, "scope", row.scope_id) != state["scope_context_key"]:
        return False
    return True


def _pull_in_repository(pull: dict, repository: str) -> bool:
    """A34: the pull's base and head both belong to the scope repository."""
    for side in ("base", "head"):
        part = pull.get(side)
        repo = part.get("repo") if isinstance(part, dict) else None
        if not isinstance(repo, dict) or repo.get("full_name") != repository:
            return False
    return True


def attempt_key(item_id: int, launch_id: int | None, revision_id: int | None) -> str:
    """Stable non-secret identity of one tracked attempt and revision.

    The dispatch nonce is a private capability, so it never enters the key.
    The launch row and the immutable revision row identify the attempt.
    """
    return f"item:{item_id}:launch:{launch_id}:revision:{revision_id}"


def notification_operation_id(key: str, outcome: str) -> str:
    """Notification identity, distinct from the committed action identity.

    An earlier applied action fact can never suppress a later notification
    result for the same attempt, and an earlier uncertain result never
    suppresses a later settled one.
    """
    return f"notification:blocker-merged:{key}:{outcome}"


async def observe_notification_uncertainty(
    db,
    *,
    item_id: int,
    revision_id: int | None = None,
    scope_id: int | None = None,
    attempt: str | None = None,
    session_factory=None,
) -> None:
    """C09: the production notification failure observer.

    The action is committed but its notification transport is unsettled.
    The outcome stays explicitly uncertain; the action is never replayed
    because its audit fact is absent. The failed notification transaction
    ends before observation, and the observation records through a fresh
    session bound to the same action database. Observation failure never
    masks the original failure.
    """
    try:
        await db.rollback()
    except Exception as caught_error:
        await recover_session(db, caught_error)
        pass
    key = attempt or attempt_key(item_id, None, revision_id)
    fresh = None
    try:
        if session_factory is None:
            from app.database import AsyncSessionLocal as session_factory
        fresh = session_factory()
        from app.services import factory_audit_service as _audit
        operation_id = notification_operation_id(key, "uncertain")
        await _audit.record_event(
            fresh,
            event_kind="lifecycle_notification",
            source=_NOTIFICATION_SOURCE,
            occurred_at=datetime.utcnow(),
            actor=_audit.derive_actor(
                actor_kind="scheduler", scheduler=_WATCHER_SCHEDULER),
            scope_id=scope_id,
            item_id=item_id,
            revision_id=revision_id,
            action_outcome="uncertain",
            sanitized_reason="notification transport unsettled after commit",
            operation_id=operation_id,
            correlation_id=operation_id,
        )
        await fresh.commit()
    except Exception:
        logger.exception(
            "Failed to record notification uncertainty for work item %s", item_id)
    finally:
        try:
            if fresh is not None:
                await fresh.close()
        except Exception:
            pass


def _repository_scope(scope):
    return (func.lower(TeamGithubScope.repo_owner) == scope.repo_owner.lower(),
            func.lower(TeamGithubScope.repo_name) == scope.repo_name.lower())


async def _lock_repository(db, scope):
    # Lock the same scope row for every poll of this repository before checking ownership.
    first_scope = select(func.min(TeamGithubScope.id)).where(*_repository_scope(scope)).scalar_subquery()
    result = await db.execute(update(TeamGithubScope).where(TeamGithubScope.id == first_scope)
                              .values(updated_at=TeamGithubScope.updated_at).execution_options(synchronize_session=False))
    return result.rowcount == 1


async def milestone_routes(db, scope):
    return dict((await db.execute(select(AgentTeamPreset.id, AgentTeamPreset.backlog_milestone)
                                 .join(TeamGithubScope, TeamGithubScope.preset_id == AgentTeamPreset.id)
                                 .where(*_repository_scope(scope)))).all())


class _PollSettings(NamedTuple):
    """What decides which issues belong to a scope."""
    owner: str
    name: str
    label: str
    milestone: str | None


async def _current_settings(db: AsyncSession, scope_id: int) -> _PollSettings | None:
    """None: the scope is gone."""
    row = (await db.execute(
        select(TeamGithubScope.repo_owner, TeamGithubScope.repo_name, TeamGithubScope.dispatch_label,
               AgentTeamPreset.backlog_milestone)
        .join(AgentTeamPreset, AgentTeamPreset.id == TeamGithubScope.preset_id)
        .where(TeamGithubScope.id == scope_id))).one_or_none()
    return row and _PollSettings(row.repo_owner, row.repo_name, row.dispatch_label, row.backlog_milestone or None)


def _settings_of(scope: TeamGithubScope, milestone: str | None) -> _PollSettings:
    return _PollSettings(scope.repo_owner, scope.repo_name, scope.dispatch_label, milestone or None)


def matches_milestone_route(routes: dict[int, str | None], team_id: int, title: str | None) -> bool:
    matches = {candidate for candidate, configured in routes.items() if configured and configured == title}
    return matches == {team_id} if routes.get(team_id) else not matches


async def _wait_issue_observations(db, scope, client, labeled):
    tracked = (await db.execute(select(
        GithubMilestoneWait.issue_number,
        GithubMilestoneWait.milestone_title,
        GithubMilestoneWait.github_updated_at,
    ).where(
        GithubMilestoneWait.scope_id == scope.id,
        GithubMilestoneWait.milestone_title.is_not(None) | GithubMilestoneWait.issue_number.in_(labeled),
    ))).all()
    # The label feed is bounded. Confirm absent waits and conflicting snapshots
    # from the same GitHub second before changing the durable observation.
    recheck = []
    for wait in tracked:
        issue = labeled.get(wait.issue_number)
        if issue is None or (
            milestone_title(issue) != wait.milestone_title
            and _parse_gh_ts(issue["updated_at"]) == wait.github_updated_at
        ):
            recheck.append(wait.issue_number)
    if not recheck:
        return labeled, {}
    await db.commit()
    try:
        confirmed = await client.get_issues_by_number(scope.repo_owner, scope.repo_name, sorted(recheck))
    except GithubRateLimited:
        raise
    except (httpx.HTTPError, GithubClientResponseError):
        logger.info("Milestone wait confirmation unavailable for scope %s", scope.id)
        confirmed = {}
    observations = {number: issue for number, issue in labeled.items() if number not in recheck}
    return observations | confirmed, confirmed


async def _reconcile_milestone_waits(db, scope, routes, observed, confirmed, admitted, repository):
    if not observed:
        return
    repository_scopes = {row.id: row for row in (await db.execute(
        select(TeamGithubScope.id, TeamGithubScope.preset_id, TeamGithubScope.dispatch_label)
        .where(*_repository_scope(scope))
    )).all()}
    ready_labels = {row.dispatch_label for row in repository_scopes.values()}
    routed_titles = {title for title in routes.values() if title}
    repository_key = repository.lower()

    waits = {}
    for record in (await db.scalars(select(GithubMilestoneWait).where(
        GithubMilestoneWait.scope_id.in_(repository_scopes),
        GithubMilestoneWait.issue_number.in_(observed),
    ).execution_options(populate_existing=True))).all():
        waits.setdefault(record.issue_number, {})[record.scope_id] = record

    prior_admissions = {}
    for row in (await db.execute(
        select(GithubWorkItem.issue_number, GithubWorkItem.scope_id, GithubWorkItem.dispatch_status,
               GithubWorkItem.github_updated_at)
        .where(GithubWorkItem.scope_id.in_(repository_scopes), GithubWorkItem.issue_number.in_(observed))
        .order_by(GithubWorkItem.created_at.desc(), GithubWorkItem.id.desc())
    )).all():
        prior_admissions.setdefault(row.issue_number, row)

    for number, issue in observed.items():
        updated_at = _parse_gh_ts(issue["updated_at"])
        records = waits.get(number, {})
        # An unstamped legacy row can come from a previous repository. Its clock
        # cannot make an observation of this repository stale.
        current_records = {scope_id: record for scope_id, record in records.items()
                           if record.repository and record.repository.lower() == repository_key}
        previous = prior_admissions.get(number)
        if (any(record.github_updated_at > updated_at for record in current_records.values())
                or previous is not None and previous.github_updated_at > updated_at):
            continue
        labels = {label["name"] for label in issue.get("labels", [])}
        title = milestone_title(issue)
        waiting_scopes = set()
        source = repository_scopes[previous.scope_id] if previous is not None else None
        fallback_admitted = (source is not None and not routes.get(source.preset_id)
                             and source.dispatch_label in labels and previous.dispatch_status not in TERMINAL_ITEMS)
        if (number not in admitted and not fallback_admitted
                and issue.get("state") == "open" and title and labels & ready_labels
                and (previous is None or previous.dispatch_status != "merged")):
            if title not in routed_titles:
                waiting_scopes = {previous.scope_id} if previous is not None else set(repository_scopes)
            else:
                # A newly configured route does not clear a wait until actual admission.
                waiting_scopes = {scope_id for scope_id, record in records.items()
                                  if record.milestone_title == title
                                  and (record.repository is None or scope_id in current_records)}
        for scope_id in records.keys() | waiting_scopes:
            record = records.get(scope_id)
            waiting_title = title if scope_id in waiting_scopes else None
            if (scope_id in current_records and record.github_updated_at == updated_at
                    and number not in confirmed and number not in admitted):
                continue
            if record is None:
                db.add(GithubMilestoneWait(scope_id=scope_id, issue_number=number,
                                          milestone_title=waiting_title, github_updated_at=updated_at,
                                          repository=repository))
            else:
                record.milestone_title = waiting_title
                record.github_updated_at = updated_at
                record.repository = repository


async def _blocked_admission_numbers(db: AsyncSession, scope: TeamGithubScope, numbers: Collection[int]) -> set[int]:
    if not numbers:
        return set()
    return set((await db.scalars(select(GithubWorkItem.issue_number).join(TeamGithubScope).where(
        *_repository_scope(scope), GithubWorkItem.issue_number.in_(numbers),
        (GithubWorkItem.dispatch_status == "merged") | (
            (GithubWorkItem.scope_id != scope.id)
            & (GithubWorkItem.dispatch_status.not_in(TERMINAL_ITEMS)
               | select(GithubWorkspace.id).where(GithubWorkspace.leased_item_id == GithubWorkItem.id).exists())
        ),
    ))).all())


def _milestone_deferral_facts():
    return deferral_facts()


def _milestone_deferral_rows(scope, *columns):
    return (
        select(*columns).select_from(GithubWorkItem)
        .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
        .join(FactoryAuditEvent, FactoryAuditEvent.item_id == GithubWorkItem.id)
        .where(
            *_repository_scope(scope),
            GithubWorkItem.dispatch_status == "cancelled",
            *_milestone_deferral_facts(),
        )
    )


@dataclass(frozen=True)
class _MilestoneDeferral:
    latest_updated_at: datetime
    current_item_id: int | None
    current_updated_at: datetime | None


async def _load_milestone_deferrals(
    db: AsyncSession, scope: TeamGithubScope, numbers: Collection[int],
) -> dict[int, _MilestoneDeferral]:
    if not numbers:
        return {}
    ranked = _milestone_deferral_rows(
        scope, GithubWorkItem.issue_number, GithubWorkItem.id.label("item_id"),
        GithubWorkItem.github_updated_at, GithubWorkItem.scope_id, GithubWorkItem.milestone_replaced_at,
        func.row_number().over(
            partition_by=GithubWorkItem.issue_number, order_by=FactoryAuditEvent.id.desc(),
        ).label("recency"),
    ).where(GithubWorkItem.issue_number.in_(numbers)).subquery()
    # The latest fact can belong to another scope or a replaced item. Also keep
    # the current same-scope departure for the confirmation and replacement gates.
    columns = ranked.c
    current = (columns.scope_id == scope.id) & columns.milestone_replaced_at.is_(None)
    rows = (await db.execute(select(ranked).where((columns.recency == 1) | current))).all()
    latest = {}
    departures = {}
    for row in rows:
        if row.recency == 1:
            latest[row.issue_number] = row.github_updated_at
        if row.scope_id == scope.id and row.milestone_replaced_at is None:
            departures[row.issue_number] = (row.item_id, row.github_updated_at)
    return {
        number: _MilestoneDeferral(updated_at, *departures.get(number, (None, None)))
        for number, updated_at in latest.items()
    }


def _returned_in_the_same_second(issue: dict, deferral: _MilestoneDeferral | None) -> bool:
    """GitHub timestamps have one-second resolution, so this return is ambiguous until it is confirmed."""
    return (deferral is not None and deferral.current_updated_at is not None
            and _parse_gh_ts(issue["updated_at"]) == deferral.current_updated_at)


async def _confirm_same_second_returns(
    db: AsyncSession, scope: TeamGithubScope, client: GithubClient, labeled: dict[int, dict],
) -> tuple[dict[int, _MilestoneDeferral], set[int]]:
    """Ask GitHub about the ambiguous returns before the writer lock.

    Give the deferrals as they were read, and the returns that GitHub confirms. Both are good only until one changes."""
    deferrals = await _load_milestone_deferrals(db, scope, labeled.keys())
    ambiguous = [number for number, issue in labeled.items()
                 if _returned_in_the_same_second(issue, deferrals.get(number))]
    if ambiguous:
        routes = await milestone_routes(db, scope)
        blocked = await _blocked_admission_numbers(db, scope, ambiguous)
        ambiguous = [number for number in ambiguous if number not in blocked
                     and matches_milestone_route(routes, scope.preset_id, milestone_title(labeled[number]))]
    await db.commit()
    if not ambiguous:
        return deferrals, set()
    current = await client.get_open_issues_by_number(scope.repo_owner, scope.repo_name, ambiguous)
    return deferrals, {
        number for number, issue in current.items()
        if milestone_title(issue) == milestone_title(labeled[number])
        and _parse_gh_ts(issue["updated_at"]) >= deferrals[number].current_updated_at
        and scope.dispatch_label in {label["name"] for label in issue.get("labels", [])}
    }


async def milestone_predecessor(db, scope, item):
    previous = await db.scalar(_milestone_deferral_rows(scope, GithubWorkItem).where(
        GithubWorkItem.issue_number == item.issue_number, GithubWorkItem.id != item.id,
    ).order_by(FactoryAuditEvent.id.desc()).limit(1))
    return (previous.id, previous.dispatch_head_ref) if previous is not None else None


async def defer_milestone_exit(db, scope, item, title, updated_at=None):
    from mcp_shim.work_remaining_protocol import public_generation

    from app.services import factory_audit_service as audit
    from app.services.github_end_stopped_item_service import EndStoppedItemRequest, end_stopped_item

    key = sha256(f"{item.id}:{item.created_at.isoformat()}:{title!r}".encode()).hexdigest()
    generation = public_generation(item.id, item.dispatch_nonce) if item.dispatch_nonce else None
    request = EndStoppedItemRequest(operation_id=f"milestone-{key}", expected_dispatch_generation=generation,
        expected_scope_revision=item.active_scope_revision, outcome="deferred",
        reason="The issue left this team's backlog milestone.", target_milestone=(title or "no milestone")[:120])
    try:
        await end_stopped_item(db, item, scope, request, allow_unstarted=True,
            actor=audit.derive_actor(actor_kind="scheduler", scheduler=_WATCHER_SCHEDULER),
            observed_github_updated_at=_parse_gh_ts(updated_at) if updated_at else None)
    except ValueError as exc:
        if item.dispatch_status != "pending" or str(exc) != "item_not_stopped":
            raise
        await _notify_milestone_exit(db, scope, item, title)


async def _notify_milestone_exit(db, scope, item, title):
    from app.models.schemas import MailMessageCreate
    from app.services.agent_mail_service import agent_mail_service
    from app.services.factory_audit_service import sanitize_text
    from app.services.github_workspace_service import github_workspace_service

    item_id = item.id
    await _lock_repository(db, scope)
    item = await db.get(GithubWorkItem, item_id, populate_existing=True)
    leased_pending = (item is not None and item.dispatch_status == "pending"
                      and await github_workspace_service.get_leased_workspace(db, item_id) is not None)
    if item is None or (item.dispatch_status not in _ACTIVE_STATUSES and not leased_pending):
        await db.commit()
        return
    subject = "Issue milestone changed"
    target = sanitize_text(title or "no milestone")
    body = f"Issue #{item.issue_number} moved to {target}. Finish or end the current attempt."
    key = sha256(f"{item.id}:{item.created_at.isoformat()}:{title!r}".encode()).hexdigest()
    members = {member.id for member in await agent_mail_service._dispatch_participants(db, item) if member}
    for member_id in members:
        await agent_mail_service.send_message(db, MailMessageCreate(kind="message", recipient_member_id=member_id,
            subject=subject, body_markdown=body), commit=False, auto_nudge=False,
            delivery_key=f"milestone:{key}:member:{member_id}")
    preset = await db.get(AgentTeamPreset, scope.preset_id, populate_existing=True)
    if preset is not None and preset.supervisor_actor_id is not None:
        delivery = f"milestone:{key}:supervisor:{preset.supervisor_actor_id}"
        if await db.scalar(select(MailMessage.id).where(MailMessage.delivery_key == delivery)) is None:
            db.add(MailMessage(kind="message", audience_type="team_preset", audience_id=str(preset.id),
                subject=subject, body_markdown=body, delivery_key=delivery,
                payload={"notice": "issue_milestone_changed", "supervisor_actor_id": preset.supervisor_actor_id}))
    elif preset is not None:
        await record_uncovered_notice(db, preset.id, "issue_milestone_changed")
    await db.commit()


class GithubWatcherService:
    def __init__(self) -> None:
        # #1238: per scope, the delivery event after which the next batch of due pull request facts starts.
        self._pull_facts_after: dict[int, int] = {}

    async def poll_scope(
        self, db: AsyncSession, scope: TeamGithubScope, client: GithubClient | None = None,
        *, dependencies: DependencyGate | None = None,
    ) -> tuple[ReadyList, dict[int, IssueLinks]] | None:
        """Give the reading of the gate for the rest of the round.

        None: no gate, the ready list could not be read, or the scope changed meanwhile.
        """
        client = client or github_client
        # #1337: the repository this poll reads. A scope PATCH can change it while the remote read waits.
        scope_id, polled_owner, polled_name = scope.id, scope.repo_owner, scope.repo_name
        design_settings, polled_label = scope.design_review, scope.dispatch_label
        label_read_started, reading = datetime.utcnow(), None
        if dependencies is None:
            labeled = await client.list_issues_with_label(polled_owner, polled_name, polled_label)
            open_labeled = {issue["number"]: issue for issue in labeled}
        else:
            try:
                reading = await dependencies.read_scope(db, scope, client)
            except GithubRateLimited:
                raise
            except (httpx.HTTPError, GithubClientResponseError) as error:
                # Only new work stops. The other stages of this scope and the other scopes go on.
                logger.warning("The ready list of scope %s could not be read: %s", scope_id, type(error).__name__)
                await operations_health_service.record_ready_list(scope_id, error)
                return None
            await operations_health_service.record_ready_list(scope_id, None)
            label_read_started, open_labeled = reading[0].read_started_at, dict(reading[0].listed)
        design_references = {}
        if open_labeled:
            already_observed = set(await db.scalars(select(GithubWorkItem.issue_number).where(
                GithubWorkItem.scope_id == scope_id,
                GithubWorkItem.issue_number.in_(open_labeled),
                GithubWorkItem.milestone_replaced_at.is_(None),
                GithubWorkItem.dispatch_status != "cancelled",
                GithubWorkItem.design_reference_observed.is_(True),
            )))
            if reading:
                await db.commit()  # no request runs in a transaction
            design_references = await observe_design_references(
                client, polled_owner, polled_name, open_labeled, already_observed,
                GithubDesignReviewSettings.model_validate(design_settings or {}),
            )
        wait_observations, confirmed_wait_issues = await _wait_issue_observations(db, scope, client, open_labeled)
        deferrals_read, confirmed_returns = await _confirm_same_second_returns(db, scope, client, open_labeled)
        if not await _lock_repository(db, scope):
            await db.rollback()
            return None
        # Under the writer lock, read the scope again. A poll of a moved or removed scope writes nothing.
        current = (await db.execute(select(
            TeamGithubScope.repo_owner, TeamGithubScope.repo_name, TeamGithubScope.design_review,
            TeamGithubScope.dispatch_label,
        ).where(TeamGithubScope.id == scope_id))).one_or_none()
        if current is None or (current.repo_owner.lower(), current.repo_name.lower()) != (
                polled_owner.lower(), polled_name.lower()) or (reading and current.dispatch_label != polled_label):
            await db.rollback()
            return None
        # A settings change invalidates only the optional design observations.
        if current.design_review != design_settings:
            design_references.clear()
        routes = await milestone_routes(db, scope)
        milestone = routes.get(scope.preset_id)
        admission_candidates = set()
        admitted = set()
        blocked = await _blocked_admission_numbers(db, scope, open_labeled.keys())
        deferrals = await _load_milestone_deferrals(db, scope, open_labeled.keys())
        # Another poll recorded a departure or a return in the same second as this snapshot. Which one is newer is
        # unknown, so this poll neither admits the issue nor changes its milestone wait. The next poll asks again.
        overtaken = {
            number for number, issue in open_labeled.items()
            if deferrals.get(number) != deferrals_read.get(number) and (
                _returned_in_the_same_second(issue, deferrals.get(number))
                or _returned_in_the_same_second(issue, deferrals_read.get(number)))
        }
        for number, issue in open_labeled.items():
            title = milestone_title(issue)
            if not matches_milestone_route(routes, scope.preset_id, title):
                continue
            if number in blocked or number in overtaken:
                continue
            if number not in confirmed_returns and _returned_in_the_same_second(issue, deferrals.get(number)):
                continue
            admission_candidates.add(number)
            admission = await self._upsert_item(
                db, scope, issue, read_started_at=label_read_started, deferrals=deferrals,
            )
            if admission:
                item, issue_is_current = admission
                admitted.add(number)
                if number in design_references and issue_is_current and not item.design_reference_observed:
                    item.design_reference = design_references[number]
                    item.design_reference_observed = True
        wait_observations = {number: issue for number, issue in wait_observations.items() if number not in overtaken}
        await _reconcile_milestone_waits(db, scope, routes, wait_observations, confirmed_wait_issues, admitted,
                                         repository=f"{polled_owner}/{polled_name}")
        # The admitted items are durable before any per-item completion runs: a later
        # rollback can then only discard that completion's own work, and the poll time
        # below is never written over upserts that were thrown away.
        await db.commit()
        # #941: a labeled issue still without a work item after its commit, poll after poll, is a finding.
        await operations_health_service.record_admissions(scope_id, admission_candidates)
        if reading:
            await withdraw_absent(db, scope, reading[0])
        # The two steps compare with ``scope``. A failure can load it again, with settings that this poll did not read.
        polled = _PollSettings(polled_owner, polled_name, polled_label, milestone or None)
        if await _current_settings(db, scope_id) == polled:
            await self._recheck_active_items(db, scope, client, milestone=milestone)
        if await _current_settings(db, scope_id) == polled:
            await self._reconcile_closed_issues(
                db, scope, client, open_labeled_numbers=frozenset(open_labeled), milestone=milestone,
                open_labeled=open_labeled, read_started_at=label_read_started)
        await github_dispatch_service.promote_deferred_retries(db, scope)
        scope.last_polled_at = datetime.utcnow()
        await db.commit()
        try:
            await self._reconcile_provisional_results(db, scope, client)
        except Exception as caught_error:
            # A34: a later-result read never blocks the poll. It runs after the
            # poll commit, so a failure here discards nothing else; its
            # results stay unresolved until a later poll.
            await recover_session(db, caught_error, discard=True)
            logger.info("Later-result reconciliation unavailable for scope %s", scope.id,
                        exc_info=True)
            await db.refresh(scope)

        try:
            await self._record_due_pull_facts(db, scope, client)
        except Exception as caught_error:
            # #1238: the facts stay due; the poll never waits for them.
            await recover_session(db, caught_error, discard=True)
            logger.info("Pull request facts unavailable for scope %s", scope_id, exc_info=True)
            await db.refresh(scope)

        # A team recorded at the upgrade gets its campaign once, through this poll's client (#1243). It runs in a
        # session of its own and keeps its failures. The campaign backlog is read by its own job.
        await resolve_upgrade_campaign(db, scope, client)
        return reading

    async def _upsert_item(
        self, db: AsyncSession, scope: TeamGithubScope, issue: dict, *, read_started_at: datetime | None = None,
        deferrals: dict[int, _MilestoneDeferral] | None = None,
    ) -> tuple[GithubWorkItem, bool] | None:
        """Stage an admission and indicate whether its issue data is current."""
        label_names = {label["name"] for label in issue.get("labels", [])}
        issue_type = "design" if scope.design_label in label_names else "code"
        github_updated_at = _parse_gh_ts(issue["updated_at"])
        number = issue["number"]
        if deferrals is None:
            deferrals = await _load_milestone_deferrals(db, scope, [number])
        deferral = deferrals.get(number)
        if deferral is not None and github_updated_at < deferral.latest_updated_at:
            return None
        existing = (
            await db.execute(
                select(GithubWorkItem).where(
                    GithubWorkItem.scope_id == scope.id,
                    GithubWorkItem.issue_number == number,
                    GithubWorkItem.milestone_replaced_at.is_(None),
                ).execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()

        if existing is not None and existing.dispatch_status == "cancelled":
            if (github_updated_at < existing.github_updated_at
                    or deferral is None or deferral.current_item_id != existing.id
                    or await db.scalar(select(GithubWorkspace.id).where(
                        GithubWorkspace.leased_item_id == existing.id)) is not None):
                return None
            existing.milestone_replaced_at = datetime.utcnow()
            await db.flush()
            existing = None

        if existing is None:
            item = GithubWorkItem(
                scope_id=scope.id,
                issue_number=number,
                issue_title=issue["title"],
                issue_url=issue["html_url"],
                github_updated_at=github_updated_at,
                issue_type=issue_type,
                dispatch_status="pending",
                dispatch_priority=priority_from_labels(label_names),
                issue_difficulty=difficulty_from_labels(label_names),
            )
            db.add(item)
            return item, True

        if (
            existing.dispatch_status in _RECOVERABLE_STATUSES
            and github_updated_at > existing.github_updated_at
            and await github_dispatch_service.can_auto_retry_from_issue_update(
                db,
                existing,
            )
        ):
            await github_dispatch_service.reset_for_retry(db, existing, automatic=True)
        if existing.dispatch_status == "pending":
            existing.issue_type = issue_type
        existing.dispatch_priority = priority_from_labels(label_names)
        observe_issue_difficulty(existing, label_names, read_started_at=read_started_at)
        issue_is_current = github_updated_at >= existing.github_updated_at
        existing.github_updated_at = github_updated_at
        existing.issue_title = issue["title"]
        held = existing.dispatch_status == "pending" and existing.dependency_hold is not None
        if not held or db.is_modified(existing):  # a held item waits for days and must not look changed (#3041)
            existing.updated_at = datetime.utcnow()
        return existing, issue_is_current

    async def _recheck_active_items(
        self, db: AsyncSession, scope: TeamGithubScope, client: GithubClient, *, milestone=None
    ) -> None:
        active = (
            await db.execute(
                select(GithubWorkItem).where(
                    GithubWorkItem.scope_id == scope.id,
                    GithubWorkItem.dispatch_status.in_(_ACTIVE_STATUSES),
                )
            )
        ).scalars().all()
        if not active:
            return
        # Scalars are captured before any await: a failed notification in
        # _complete_and_notify rolls back and expires the loaded rows.
        pending = [(item.id, item.issue_number) for item in active]
        scope_id, polled = scope.id, _settings_of(scope, milestone)
        await db.commit()  # no request runs in a transaction
        current = await client.get_issues_by_number(polled.owner, polled.name, [number for _, number in pending])
        for item_id, issue_number in pending:
            if await _current_settings(db, scope_id) != polled:
                return  # The answer is for other settings. The next poll asks again.
            await self._isolated(db, scope, item_id,
                                 lambda item_id=item_id, issue_number=issue_number:
                                 self._recheck_one(db, scope, current, item_id, issue_number, milestone))

    async def _isolated(self, db: AsyncSession, scope: TeamGithubScope, item_id: int, work) -> None:
        """Run one item's work so its failure never aborts the poll or discards another item's work."""
        try:
            await work()
        except Exception:
            logger.warning("Completion failed for work item %s; the poll continues with the other items",
                           item_id, exc_info=True)
            await db.rollback()
            await db.refresh(scope)

    async def _recheck_one(self, db: AsyncSession, scope: TeamGithubScope, current: dict,
                           item_id: int, issue_number: int, milestone=None) -> None:
        item = await db.get(GithubWorkItem, item_id, populate_existing=True)
        if item is None or item.dispatch_status not in _ACTIVE_STATUSES:
            return
        issue = current.get(issue_number)
        if issue is not None and issue.get("state") == "closed":
            # T01: active work completes only when no continuing authority
            # exists at the terminal write.
            await self._complete_and_notify(
                db, scope, item,
                fact_source="github_watcher_service._recheck_active_items", issue=issue,
                guard_continuation=True)
            return
        if issue is not None and milestone and milestone_title(issue) != milestone:
            await _notify_milestone_exit(db, scope, item, milestone_title(issue))
            return
        still_labeled = issue is not None and any(
            label["name"] == scope.dispatch_label for label in issue.get("labels", [])
        )
        if not still_labeled:
            await github_dispatch_service.escalate(
                db,
                item,
                "dispatch_label_removed",
                "The dispatch label was removed from the issue.",
            )

    async def _defer_current(self, db, scope, item_id, issue, read_started_at):
        item = await db.get(GithubWorkItem, item_id, populate_existing=True)
        observed = issue.get("updated_at")
        if item is not None and item.dispatch_status in ("pending", *_RECOVERABLE_STATUSES) and (
                observed is None or _parse_gh_ts(observed) >= item.github_updated_at):
            if observed and _parse_gh_ts(observed) == item.github_updated_at and await db.scalar(
                    select(GithubWorkItem.id).where(GithubWorkItem.id == item_id, written_since(read_started_at))):
                return  # the next poll reads the issue again
            await defer_milestone_exit(db, scope, item, milestone_title(issue), observed)

    async def _reconcile_closed_issues(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        client: GithubClient,
        *,
        open_labeled_numbers: frozenset[int] = frozenset(),
        milestone=None,
        open_labeled=None,
        read_started_at: datetime | None = None,
    ) -> None:
        stalled = (
            await db.execute(
                select(GithubWorkItem).where(
                    GithubWorkItem.scope_id == scope.id,
                    GithubWorkItem.dispatch_status.in_(
                        (*_CLOSED_ISSUE_RECONCILABLE_STATUSES, "pending")
                        if milestone else _CLOSED_ISSUE_RECONCILABLE_STATUSES
                    ),
                )
            )
        ).scalars().all()
        # Presence in the open labeled response proves an issue is open; absence
        # proves nothing, so absent issues must still be fetched by number.
        stalled = [
            item
            for item in stalled
            if milestone or item.issue_number not in open_labeled_numbers
        ]
        if not stalled:
            return
        # Scalars are captured before any await. A failed notification below
        # rolls the session back and expires every loaded row, so later loop
        # entries must never read attributes from the original objects.
        pending = [(item.id, item.issue_number, item.pr_number) for item in stalled]
        missing = [number for _, number, _ in pending if number not in open_labeled_numbers]
        current = dict(open_labeled or {})
        read_started_at = read_started_at or datetime.utcnow()
        scope_id, polled = scope.id, _settings_of(scope, milestone)
        if missing:
            await db.commit()  # no request runs in a transaction
            current.update(await client.get_issues_by_number(polled.owner, polled.name, missing))
        for item_id, issue_number, pr_number in pending:
            if await _current_settings(db, scope_id) != polled:
                return  # The answers are for other settings. The next poll asks again.
            issue = current.get(issue_number)
            if issue is not None and issue.get("state") != "closed" and milestone and milestone_title(issue) != milestone:
                await self._isolated(db, scope, item_id,
                    lambda: self._defer_current(db, scope, item_id, issue, read_started_at))
                continue
            if issue is None or issue.get("state") != "closed":
                continue
            proof = None
            if pr_number is not None:
                # A30: a cached escalation reason is an old observation and
                # proves nothing now. Only fresh scoped proof that every pull
                # of this attempt is closed unmerged ends it without delivery.
                proof = await self._prove_closed_unmerged(db, scope, client, item_id)
                if await _current_settings(db, scope_id) != polled:
                    return
                if proof is None:
                    logger.info(
                        "Work item %s (issue #%s) has a closed issue but PR #%s has no "
                        "current closed-unmerged proof; leaving it for the verification path",
                        item_id,
                        issue_number,
                        pr_number,
                    )
                    continue
            # Re-read the real row: it is current even after an earlier
            # entry's notification failure rolled the session back.
            item = await db.get(GithubWorkItem, item_id, populate_existing=True)
            if (
                item is None
                or item.dispatch_status not in _CLOSED_ISSUE_RECONCILABLE_STATUSES
                or (item.pr_number is not None and proof is None)
            ):
                continue
            if (proof is not None and _attempt_identity(item) != proof["identity"]) or (
                    await self._attempt_continues(db, item_id)):
                # A30/T01: a changed attempt or any continuation keeps the item.
                # The terminal claim below rechecks the same conditions at write.
                continue
            await self._isolated(db, scope, item_id, lambda item=item, issue=issue, proof=proof:
                self._complete_and_notify(
                    db, scope, item,
                    fact_source="github_watcher_service._reconcile_closed_issues", issue=issue,
                    closed_unmerged=proof is not None, pull_proof=proof,
                    guard_continuation=True))

    async def _prove_closed_unmerged(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        client: GithubClient,
        item_id: int,
    ) -> dict | None:
        """A30: fresh scoped proof that an attempt's pulls are all closed unmerged.

        The attempt identity is captured before any network read. The
        attempt's pull inventory is read through the scoped client and checked
        with the verification identity contracts. Any merged or open pull, an
        identity failure, an unclassifiable pull, a read error or an empty
        inventory returns None, so no non-delivery is recorded. Merged
        evidence stays with the verification merge paths.
        """
        from app.services.github_approval_service import github_approval_service
        from app.services.github_verification_service import (
            GithubVerificationService,
            github_verification_service,
        )

        item = await db.get(GithubWorkItem, item_id, populate_existing=True)
        if (item is None or item.pr_number is None or item.dispatch_head_ref is None
                or item.dispatch_status not in _CLOSED_ISSUE_RECONCILABLE_STATUSES):
            return None
        identity = _attempt_identity(item)
        pr_number = item.pr_number
        if await self._attempt_continues(db, item_id):
            return None
        head_ref, base_ref = item.dispatch_head_ref, item.dispatch_base_ref
        await db.commit()  # no request runs in a transaction
        try:
            token = await github_approval_service.github_read_token(scope)
            base = await github_verification_service.normalize_base_ref(
                scope, client, token=token, base_ref=base_ref)
            pulls = await github_verification_service._list_attempt_pulls(
                scope, client, head_ref=head_ref, base=base, token=token)
            item = await db.get(GithubWorkItem, item_id, populate_existing=True)
            if item is None or _attempt_identity(item) != identity:
                return None
            numbers: dict[int, dict] = {}
            for pull in pulls or []:
                number = GithubVerificationService._pull_number(pull)
                if number in numbers and numbers[number] != pull:
                    return None
                numbers[number] = pull
                if GithubVerificationService._classify_pull(pull) != "closed_unmerged":
                    return None
                GithubVerificationService._verify_pull_identity(
                    pull, scope, item, expected_base=base, verify_author=True)
        except Exception as caught_error:
            await recover_session(db, caught_error)
            logger.info("Closed-unmerged proof unavailable for work item %s", item_id,
                        exc_info=True)
            return None
        if pr_number not in numbers:
            return None
        return {
            "identity": identity,
            "pull_numbers": sorted(numbers),
            "pull_closed_at": numbers[pr_number].get("closed_at"),
            "observed_at": datetime.utcnow(),
        }

    async def _reconcile_provisional_results(
        self, db: AsyncSession, scope: TeamGithubScope, client: GithubClient
    ) -> int:
        """A34: a bounded, fair later-result reconciliation; returns attempts read.

        Candidates are retained attempts of this scope with no delivered
        fact, whose result is unknown or closed without delivery, on a work
        item that still exists. No age limit applies. A persisted round-robin
        cursor reads at most _PROVISIONAL_BATCH attempts per poll, so every
        candidate is read within ceil(N / batch) polls. A verified merged pull
        records delivery on the original attempt; nothing else is written and
        no work item field changes.
        """
        from app.models.database import FactoryAuditEvent, FactoryResultCursor
        from app.services import factory_audit_service as _audit
        from app.services.github_verification_service import GithubVerificationService

        rows = (await db.execute(
            select(FactoryAuditEvent.id, FactoryAuditEvent.item_id,
                   FactoryAuditEvent.item_context_key, FactoryAuditEvent.scope_context_key,
                   FactoryAuditEvent.team_context_key, FactoryAuditEvent.delivery_outcome,
                   FactoryAuditEvent.context_snapshot)
            .where(FactoryAuditEvent.scope_id == scope.id,
                   FactoryAuditEvent.event_kind == "delivery_evidence",
                   FactoryAuditEvent.item_id.is_not(None))
            .order_by(FactoryAuditEvent.id))).all()
        attempts: dict[str, dict] = {}
        for row in rows:
            snapshot = row.context_snapshot if isinstance(row.context_snapshot, dict) else {}
            attempt = snapshot.get("attempt")
            if not attempt or not row.item_context_key:
                continue
            # T04: the original attempt context: its lifetime keys and its
            # first recorded type. Later facts never take the current type.
            state = attempts.setdefault(f"{row.item_context_key}|{attempt}", {
                "attempt": attempt, "item_id": row.item_id, "delivered": False,
                "item_context_key": row.item_context_key,
                "scope_context_key": row.scope_context_key,
                "team_context_key": row.team_context_key,
                "issue_type": snapshot.get("issue_type")})
            if state["issue_type"] is None:
                state["issue_type"] = snapshot.get("issue_type")
            state["delivered"] = state["delivered"] or row.delivery_outcome == "delivered"
            state["latest_id"] = row.id
            state["snapshot"] = snapshot
            state["outcome"] = row.delivery_outcome
        candidates = sorted(
            (state for state in attempts.values()
             if not state["delivered"]
             and state["outcome"] in ("unknown", "closed_without_delivery")),
            key=lambda state: state["latest_id"])
        if not candidates:
            return 0
        cursor = await db.get(FactoryResultCursor, scope.id)
        after = cursor.last_event_id if cursor is not None and cursor.last_event_id else 0
        ordered = ([state for state in candidates if state["latest_id"] > after]
                   + [state for state in candidates if state["latest_id"] <= after])
        batch = ordered[:_PROVISIONAL_BATCH]
        if cursor is None:
            cursor = FactoryResultCursor(scope_id=scope.id)
            db.add(cursor)
        cursor.last_event_id = batch[-1]["latest_id"]
        cursor.updated_at = datetime.utcnow()
        await db.commit()
        repository = f"{scope.repo_owner}/{scope.repo_name}"
        captured_scope = (scope.id, scope.repo_owner, scope.repo_name)
        for state in batch:
            snapshot = state["snapshot"]
            match = _ARTIFACT_PR.match(snapshot.get("artifact") or "")
            proven_artifact = match is not None and match.group(1) == repository
            pr_number = int(match.group(2)) if proven_artifact else snapshot.get("pr_number")
            if not isinstance(pr_number, int) or pr_number <= 0:
                continue
            try:
                item = await db.get(GithubWorkItem, state["item_id"], populate_existing=True)
                if item is None or not await self._original_context_holds(
                        db, item, state, captured_scope):
                    continue
                current_attempt, _, _ = await _audit.item_attempt(db, item)
                is_current = current_attempt == state["attempt"] and item.pr_number == pr_number
                if not proven_artifact and not is_current:
                    # Without a proven artifact only the current attempt's own
                    # head can bind a pull to this attempt.
                    continue
                await db.commit()  # no request runs in a transaction
                pull = await client.get_pull(captured_scope[1], captured_scope[2], pr_number)
                if (GithubVerificationService._classify_pull(pull) != "merged"
                        or GithubVerificationService._pull_number(pull) != pr_number
                        or not _pull_in_repository(pull, repository)):
                    continue
                # T04: recheck the original lifetime, scope and repository after
                # the external read. A deleted, replaced or moved item gets no fact.
                item = await db.get(GithubWorkItem, state["item_id"], populate_existing=True)
                if item is None or not await self._original_context_holds(
                        db, item, state, captured_scope):
                    continue
                head = pull.get("head") if isinstance(pull.get("head"), dict) else {}
                if is_current and (item.dispatch_head_ref is None
                                   or head.get("ref") != item.dispatch_head_ref):
                    continue
                key = _ATTEMPT_KEY.match(state["attempt"])
                if key is None:
                    continue
                revision_id = None if key.group(3) == "None" else int(key.group(3))
                launch = snapshot.get("launch_attempt") or _audit.launch_attempt_key(
                    item.id, None if key.group(2) == "None" else int(key.group(2)))
                await _audit.record_merged_delivery(
                    db, item, pull,
                    source="github_watcher_service._reconcile_provisional_results",
                    attempt_identity=(state["attempt"], revision_id, launch), verified_pr_number=pr_number,
                    original_context={
                        "item_context_key": state["item_context_key"],
                        "scope_context_key": state["scope_context_key"],
                        "team_context_key": state["team_context_key"],
                        "issue_type": state["issue_type"]})
                # B4 F01: the insert holds the SQLite writer, so no other
                # session can commit a deletion or reuse until this commit.
                # Validate the original context again under that writer; a
                # replacement that won before the insert rolls the fact back.
                if not await _context_still_original(
                        db, state["item_id"], state, captured_scope):
                    await db.rollback()
                    await db.refresh(scope)
                    continue
                await db.commit()
            except Exception as caught_error:
                await recover_session(db, caught_error, discard=True)
                logger.info("Later result unavailable for attempt %s", state["attempt"],
                            exc_info=True)
                try:
                    await db.refresh(scope)
                except Exception as caught_error:
                    await recover_session(db, caught_error)
                    pass
        return len(batch)

    async def _record_due_pull_facts(
        self, db: AsyncSession, scope: TeamGithubScope, client: GithubClient
    ) -> None:
        """#1238: read and record the facts of merged pull requests that are due, a bounded batch in rotation.

        The merge itself is already recorded. A failed or mismatched read writes nothing: the pull request stays due
        and a later poll reads it again. The rotation is per process; the due list is durable.
        """
        from app.services import factory_audit_service as _audit
        from app.services.github_pr_size import observe_pull_size

        scope_id, owner, name = scope.id, scope.repo_owner, scope.repo_name
        globs = scope.size_exclusion_globs or []
        attribute_cache: dict[tuple[str, str, str], bytes] = {}
        repository = f"{owner}/{name}"
        # Only the repository the scope watches now can be read for a pull request.
        batch = await _audit.due_pull_facts(
            db, scope_id, repository=repository, after=self._pull_facts_after.get(scope_id, 0),
            limit=_PULL_FACTS_BATCH)
        for due in batch:
            match = _ARTIFACT_PR.match(due.artifact)
            if match is None:
                self._pull_facts_after[scope_id] = due.event_id
                continue
            number = int(match.group(2))
            await db.commit()  # no transaction stays open during the external read
            try:
                pull = await client.get_pull(owner, name, number)
                if await self._pull_is_merged_here(db, pull, number, scope_id, due.scope_context_key, repository):
                    await db.commit()
                    line_size = await observe_pull_size(client, owner, name, pull, globs, attribute_cache=attribute_cache)
                    if await self._pull_is_merged_here(db, pull, number, scope_id, due.scope_context_key, repository):
                        await _audit.record_pull_request_facts(db, scope_id=scope_id, due=due, pull=pull,
                                                               line_size=line_size)
                        await db.commit()
            except GithubRateLimited:
                logger.info("Pull request facts wait for the GitHub quota of scope %s", scope_id)
                break
            except Exception as caught_error:
                await recover_session(db, caught_error, discard=True)
                logger.info("Pull request facts unavailable for %s", due.artifact, exc_info=True)
            self._pull_facts_after[scope_id] = due.event_id

    @staticmethod
    async def _pull_is_merged_here(
        db: AsyncSession, pull: object, number: int, scope_id: int, scope_context_key: str, repository: str
    ) -> bool:
        """#1238: the answer is this merged pull request, and the scope still watches its repository."""
        from app.services import factory_audit_service as _audit
        from app.services.github_verification_service import GithubVerificationService

        if not isinstance(pull, dict) or pull.get("number") != number:
            return False
        base = pull.get("base")
        base_repo = base.get("repo") if isinstance(base, dict) else None
        full_name = base_repo.get("full_name") if isinstance(base_repo, dict) else None
        # GitHub names are case-insensitive; the answer carries GitHub's own spelling.
        if not isinstance(full_name, str) or full_name.lower() != repository.lower():
            return False
        # The single-pull endpoint states the merge itself. A contradictory answer is not evidence.
        if (GithubVerificationService._classify_pull(pull) != "merged" or pull.get("merged") is not True
                or _audit._parse_time(pull.get("merged_at")) is None):
            return False
        row = (await db.execute(select(TeamGithubScope.repo_owner, TeamGithubScope.repo_name).where(
            TeamGithubScope.id == scope_id))).first()
        return (row is not None and f"{row.repo_owner}/{row.repo_name}".lower() == repository.lower()
                and await _audit.current_context_key(db, "scope", scope_id) == scope_context_key)

    async def _original_context_holds(
        self, db: AsyncSession, item: GithubWorkItem, state: dict, captured_scope: tuple
    ) -> bool:
        """T04: the item is still the original lifetime, scope and repository."""
        return await _context_still_original(db, item.id, state, captured_scope)

    async def _attempt_continues(self, db: AsyncSession, item_id: int) -> bool:
        """R02/A30: a pending approval, live revision or requested retry continues it."""
        from app.models.database import GithubApprovalRequest

        item = await db.get(GithubWorkItem, item_id, populate_existing=True)
        if item is None or item.retry_requested_at is not None:
            return True
        pending_request = (await db.scalars(select(GithubApprovalRequest.id).where(
            GithubApprovalRequest.work_item_id == item_id,
            GithubApprovalRequest.status == "pending",
        ).limit(1))).first()
        live_revision = (await db.scalars(select(GithubAttemptScopeRevision.id).where(
            GithubAttemptScopeRevision.work_item_id == item_id,
            GithubAttemptScopeRevision.status.not_in(_TERMINAL_REVISION_STATUSES),
        ).limit(1))).first()
        return pending_request is not None or live_revision is not None

    async def _claim_terminal(
        self,
        db: AsyncSession,
        item_id: int,
        *,
        status: str,
        nonce: str | None,
        launch_id: int | None,
        revision: int | None,
        pr_number: int | None,
        guard_continuation: bool,
    ) -> bool:
        """T01: claim the terminal transition atomically; True when it holds.

        One conditional UPDATE applies the captured status and attempt
        identity. With ``guard_continuation`` it also requires no requested
        retry, no pending approval request and no live revision, evaluated
        at the write. The claim leaves the transaction open, so the caller's
        result fact commits with it or not at all.
        """
        from sqlalchemy import exists, update

        from app.models.database import GithubApprovalRequest

        def same(column, value):
            return column.is_(None) if value is None else column == value

        conditions = [
            GithubWorkItem.id == item_id,
            GithubWorkItem.dispatch_status == status,
            same(GithubWorkItem.dispatch_nonce, nonce),
            same(GithubWorkItem.launch_id, launch_id),
            same(GithubWorkItem.active_scope_revision, revision),
            same(GithubWorkItem.pr_number, pr_number),
        ]
        if guard_continuation:
            conditions += [
                GithubWorkItem.retry_requested_at.is_(None),
                ~exists().where(
                    GithubApprovalRequest.work_item_id == item_id,
                    GithubApprovalRequest.status == "pending"),
                ~exists().where(
                    GithubAttemptScopeRevision.work_item_id == item_id,
                    GithubAttemptScopeRevision.status.not_in(_TERMINAL_REVISION_STATUSES)),
            ]
        result = await db.execute(
            update(GithubWorkItem).where(*conditions).values(
                dispatch_status="completed", escalation_reason=None,
                updated_at=datetime.utcnow(),
            ).execution_options(synchronize_session=False))
        return result.rowcount == 1

    async def _complete_and_notify(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        *,
        fact_source: str = "github_watcher_service._complete_and_notify",
        issue: dict | None = None,
        closed_unmerged: bool = False,
        pull_proof: dict | None = None,
        guard_continuation: bool = False,
    ) -> None:
        """Complete a closed-issue item and notify its team.

        ``fact_source`` names the actual watcher caller. Closure alone never
        proves a merge: a non-null PR number on a closed issue does not prove
        delivery. R02: an issue that GitHub closed as not planned or
        duplicate, with no PR, is sourced terminal non-delivery at the issue
        closure time. A30: ``pull_proof`` is fresh scoped proof that every
        pull of the attempt is closed unmerged. That result is a conjunction of
        current conditions, so its result time stays unknown; the pull and
        issue closure times are kept as separate source times.
        """
        # Immutable scalars are captured before any await or commit so the
        # failure path never touches expired ORM state.
        captured_item_id = item.id
        captured_scope_id = scope.id
        captured_preset_id = scope.preset_id
        captured_launch_id = item.launch_id
        captured_active_revision = item.active_scope_revision
        captured_nonce = item.dispatch_nonce
        captured_status = item.dispatch_status
        captured_pr_number = item.pr_number
        # The original attempt is the revision row of this item, dispatch
        # attempt and active revision number. The newest row for the item
        # alone could belong to a different attempt.
        captured_revision_id = None
        if captured_nonce is not None:
            captured_revision_id = (await db.scalars(
                select(GithubAttemptScopeRevision.id).where(
                    GithubAttemptScopeRevision.work_item_id == captured_item_id,
                    GithubAttemptScopeRevision.dispatch_nonce == captured_nonce,
                    GithubAttemptScopeRevision.revision == captured_active_revision,
                ).limit(1)
            )).first()
        captured_attempt = attempt_key(
            captured_item_id, captured_launch_id, captured_revision_id)
        # T01: one atomic guarded terminal claim. The conditional UPDATE takes
        # the SQLite writer and evaluates the captured attempt identity and,
        # for reconciled items, the absence of any continuing authority at
        # the write itself. A lost claim records no result fact and completes
        # nothing; counters, leases and notices are unchanged.
        if not await self._claim_terminal(
                db, captured_item_id, status=captured_status, nonce=captured_nonce,
                launch_id=captured_launch_id, revision=captured_active_revision,
                pr_number=captured_pr_number, guard_continuation=guard_continuation):
            await db.rollback()
            logger.info("Terminal claim lost for work item %s; nothing recorded",
                        captured_item_id)
            try:
                await db.refresh(scope)
            except Exception as caught_error:
                await recover_session(db, caught_error)
                pass
            return
        # A28-A35/C02: the terminal transition records its sourced outcome
        # fact in the same transaction. Issue closure alone is terminal
        # tracking: neither closure nor a non-null PR number proves a merge,
        # so the outcome stays unknown. Merge evidence is recorded by the
        # verification merge paths, which read the pull request.
        from app.services import factory_audit_service as _audit
        issue = issue if isinstance(issue, dict) else {}
        state_reason = issue.get("state_reason")
        closed_at = _audit._parse_time(issue.get("closed_at"))
        artifact = None
        fact_time = None
        snapshot: dict = {}
        if isinstance(issue.get("closed_at"), str):
            snapshot["issue_closed_at"] = issue["closed_at"]
        if closed_unmerged and pull_proof is not None:
            outcome, completion, source_of_fact = (
                "closed_without_delivery", "pr_closed_unmerged",
                "github_pull_request_closed_unmerged")
            artifact = f"{scope.repo_owner}/{scope.repo_name}/pull/{item.pr_number}"
            if isinstance(pull_proof.get("pull_closed_at"), str):
                snapshot["pull_closed_at"] = pull_proof["pull_closed_at"]
        elif state_reason in ("not_planned", "duplicate") and item.pr_number is None:
            outcome, completion, source_of_fact = (
                "closed_without_delivery", f"issue_closed_{state_reason}",
                "github_issue_state_reason")
            fact_time = closed_at
        else:
            outcome, completion, source_of_fact = "unknown", "closed_unproven", fact_source
        await _audit.record_delivery_fact(
            db,
            item_id=captured_item_id,
            revision_id=captured_revision_id,
            scope_id=captured_scope_id,
            delivery_outcome=outcome,
            completion_kind=completion,
            fact_source=source_of_fact,
            fact_time=fact_time,
            artifact=artifact,
            attempt=captured_attempt,
            launch_attempt=_audit.launch_attempt_key(captured_item_id, captured_launch_id),
            snapshot=snapshot or None,
            source=fact_source,
        )
        # The claim already wrote the transition; the fact and the claim
        # commit together, and an audit failure rolls both back.
        from app.services.github_terminal_revision_service import complete_current_revision
        await complete_current_revision(db, item, source=fact_source, terminal_status="completed")
        await db.commit()
        await db.refresh(item)
        try:
            slots = (
                await db.execute(
                    select(AgentTeamSlot)
                    .where(AgentTeamSlot.preset_id == captured_preset_id)
                    .order_by(AgentTeamSlot.position, AgentTeamSlot.id)
                )
            ).scalars().all()
            await github_dispatch_service.notify_blocker_merged(db, scope, item, slots)
            operation_id = notification_operation_id(captured_attempt, "applied")
            await _audit.record_event(
                db,
                event_kind="lifecycle_notification",
                source=_NOTIFICATION_SOURCE,
                occurred_at=datetime.utcnow(),
                actor=_audit.derive_actor(
                    actor_kind="scheduler", scheduler=_WATCHER_SCHEDULER),
                scope_id=captured_scope_id,
                item_id=captured_item_id,
                revision_id=captured_revision_id,
                action_outcome="applied",
                sanitized_reason="blocker-merged notification sent",
                operation_id=operation_id,
                correlation_id=operation_id,
            )
            await db.commit()
        except Exception as caught_error:
            await recover_session(db, caught_error, discard=True)
            logger.exception(
                "Failed to send blocker-merged notification for work item %s",
                captured_item_id,
            )
            # The committed transition is never replayed. Its unsettled
            # notification is observed as uncertain in a fresh session.
            await observe_notification_uncertainty(
                db,
                item_id=captured_item_id,
                revision_id=captured_revision_id,
                scope_id=captured_scope_id,
                attempt=captured_attempt,
                session_factory=getattr(self, "observer_session_factory", None),
            )
            try:
                # Callers keep using the scope after this entry.
                await db.refresh(scope)
            except Exception as caught_error:
                await recover_session(db, caught_error)
                pass


github_watcher_service = GithubWatcherService()
