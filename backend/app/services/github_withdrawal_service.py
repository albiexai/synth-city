"""Withdraw an item that has not started, when its issue was closed or lost the ready label (DP-D8, #2697).

Nobody is alarmed: no Mail, no attention entry, no finding. The row becomes history, and the next poll that finds the
label makes a new item. The poll calls this only with a dependency gate, and the start check with DP-D10a.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Literal

from sqlalchemy import ColumnElement, and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import AgentTeamPreset, GithubWorkItem, TeamGithubScope
from app.services import factory_audit_service as audit
from app.services import github_coordination_service
from app.services.campaign_record_service import milestone_title
from app.services.dependency_hold_service import load_waiting
from app.services.ready_list_service import ReadyList
from app.services.unstarted_release import Reservation, release_unstarted

_NOTES = {
    "label_removed": "Withdrawn before the start: the issue lost its ready label.",
    "issue_closed": "Withdrawn before the start: the issue was closed.",
}


def _updated_at(issue: Mapping) -> datetime:
    return datetime.fromisoformat(issue["updated_at"]).astimezone(timezone.utc).replace(tzinfo=None)


def written_since(read_started_at: datetime) -> ColumnElement[bool]:
    """A faster poll can have written the item after this reading began.

    GitHub's times have one second. For an issue with the same time, such an item is the newer one.
    """
    item = GithubWorkItem
    # A held item that did not change keeps its `updated_at`, but not the time of its check.
    return or_(item.updated_at >= read_started_at,
               func.coalesce(item.dependency_checked_at, item.updated_at) >= read_started_at)


def _still_as_read(scope: TeamGithubScope, issue: Mapping) -> Sequence[ColumnElement[bool]]:
    """The reading is not older than the item, and the scope still names the repository of the issue."""
    owner, name = issue["repository_url"].lower().split("/")[-2:]
    return (
        GithubWorkItem.github_updated_at <= _updated_at(issue),
        exists().where(TeamGithubScope.id == scope.id, func.lower(TeamGithubScope.repo_owner) == owner,
                       func.lower(TeamGithubScope.repo_name) == name),
    )


def reading_is_newer(issue: Mapping, read_started_at: datetime) -> ColumnElement[bool]:
    item, updated_at = GithubWorkItem, _updated_at(issue)
    return or_(item.github_updated_at < updated_at,
               and_(item.github_updated_at == updated_at, ~written_since(read_started_at)))


async def withdraw_unstarted(
    db: AsyncSession, scope: TeamGithubScope, reservation: Reservation, *,
    issue: Mapping, observed_at: datetime, reason: Literal["label_removed", "issue_closed"],
) -> bool:
    """End the item, give back what it had reserved and record it, in one transaction.

    ``observed_at``: when the issue was read, in naive UTC. ``db`` must have no pending writes: this commits.
    False: an operator hold is active, something changed after the reading, or the push credential could not be
    revoked. Then the item keeps its reservation, and the next poll tries again.
    """
    if github_coordination_service.hold_code():
        return False
    now = datetime.utcnow()

    async def record() -> None:
        # Not `stopped_work_item_ended`: that one counts as a departure from the campaign.
        await audit.record_event(
            db, event_kind="work_item_withdrawn", source="github_withdrawal_service.withdraw_unstarted",
            occurred_at=now, fact_time=observed_at,
            actor=audit.derive_actor(actor_kind="scheduler", scheduler="github_watcher"),
            scope_id=scope.id, item_id=reservation.item_id, action_outcome="applied", sanitized_reason=reason,
            before_values={"dispatch_status": "pending"}, after_values={"dispatch_status": "cancelled"})

    withdrawn = await release_unstarted(
        db, scope, reservation, audit=record, only_if=(*_still_as_read(scope, issue), reading_is_newer(issue, observed_at)),
        then=dict(dispatch_status="cancelled", pending_reason=None, status_note=_NOTES[reason],
                  milestone_replaced_at=now))
    await db.commit()  # a refused release reads its rows again, and the caller can ask GitHub next
    return withdrawn


async def withdraw_absent(db: AsyncSession, scope: TeamGithubScope, ready: ReadyList) -> None:
    """Withdraw every waiting item whose issue is closed or not ready any more, also a held, marked or paused one.

    ``db`` must have no pending writes: this commits.
    """
    if github_coordination_service.hold_code():
        return
    label = scope.dispatch_label
    milestone = await db.scalar(select(AgentTeamPreset.backlog_milestone).where(AgentTeamPreset.id == scope.preset_id))
    for item in await load_waiting(db, scope):
        issue = ready.issue(item.issue_number)
        if item.started or issue is None:  # None: unreadable, or newer than this reading
            continue
        if issue["state"] == "closed":
            reason = "issue_closed"
        elif milestone and milestone_title(issue) != milestone:
            # The poll defers it, but not while it has a workspace.
            if item.reserved:
                await release_unstarted(
                    db, scope, item.reservation, only_if=_still_as_read(scope, issue),
                    then=dict(dispatch_status="pending", pending_reason=None, status_note=None))
                await db.commit()
            continue
        elif label not in {entry["name"] for entry in issue["labels"]}:
            reason = "label_removed"
        else:
            continue
        await withdraw_unstarted(
            db, scope, item.reservation, issue=issue, observed_at=ready.read_started_at, reason=reason)
