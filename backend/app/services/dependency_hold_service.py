"""Store whether a waiting item is held by its dependencies, and give back what a held item had reserved (#2698).

A round reads GitHub for a while, so everything here is a conditional write: it changes the item only while the item,
its mark and its scope are those that the round read, and only when no later round has decided.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

from sqlalchemy import ColumnElement, case, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import GithubWorkItem, GithubWorkspace, TeamGithubScope
from app.services import github_coordination_service
from app.services.dependency_projection import project, reader_for
from app.services.dependency_rules import BaseTarget, Evaluation, to_json
from app.services.github_dispatch_service import (
    _ATTEMPT_MARKERS, WORKSPACE_NOT_RELEASED, _identity_value_clause, _item_identity_clause, refused_workspace_is_kept,
)
from app.services.github_work_item_disposition_service import disposition_condition
from app.services.unstarted_release import Reservation, release_unstarted, reservation_of
from app.services.work_item_states import disposition_kind


@dataclass(frozen=True)
class WaitingItem:
    """An item as one round read it: pending, or stopped with a "waiting" mark. The decision is for exactly this item."""

    issue_number: int
    started: bool
    retry_requested_at: datetime | None
    reservation: Reservation
    reserved: bool  # an attempt was prepared, or a workspace is leased
    scope: tuple[int, str, str, str]  # id, owner, name and base branch
    mark_issue: int | None  # the issue that its mark waits for
    stopped: bool


def waiting_item(scope: TeamGithubScope, item: GithubWorkItem, workspace: GithubWorkspace | None) -> WaitingItem:
    return WaitingItem(
        issue_number=item.issue_number, started=item.first_brief_at is not None,
        retry_requested_at=item.retry_requested_at, reservation=reservation_of(item, workspace),
        reserved=workspace is not None or any(getattr(item, marker) is not None for marker in _ATTEMPT_MARKERS),
        scope=(scope.id, scope.repo_owner, scope.repo_name, scope.base_ref),
        mark_issue=item.attention_disposition["dependency_issue_number"]
        if disposition_kind(item.dispatch_status, item.attention_disposition) == "waiting" else None,
        stopped=item.dispatch_status == "escalated")


async def load_waiting(db: AsyncSession, scope: TeamGithubScope) -> list[WaitingItem]:
    """The current items of a scope that wait. ``db`` must have no pending writes: this ends the transaction."""
    rows = (await db.execute(
        select(GithubWorkItem, GithubWorkspace)
        .outerjoin(GithubWorkspace, GithubWorkspace.leased_item_id == GithubWorkItem.id)
        .where(GithubWorkItem.scope_id == scope.id, GithubWorkItem.milestone_replaced_at.is_(None),
               or_(GithubWorkItem.dispatch_status == "pending", disposition_condition("waiting")))
        .order_by(GithubWorkItem.issue_number).execution_options(populate_existing=True))).all()
    waiting = [waiting_item(scope, item, workspace) for item, workspace in rows]
    await db.commit()
    return waiting


def _as_read(item: WaitingItem) -> Sequence[ColumnElement[bool]]:
    """What ``release_unstarted`` does not compare itself."""
    scope_id, owner, name, base_ref = item.scope
    started = GithubWorkItem.first_brief_at.is_not(None)
    return (
        GithubWorkItem.milestone_replaced_at.is_(None), started if item.started else ~started,
        _identity_value_clause(GithubWorkItem.retry_requested_at, item.retry_requested_at),
        exists().where(TeamGithubScope.id == scope_id, TeamGithubScope.repo_owner == owner,
                       TeamGithubScope.repo_name == name, TeamGithubScope.base_ref == base_ref),
    )


def _no_later_decision(evaluation: Evaluation) -> ColumnElement[bool]:
    checked = GithubWorkItem.dependency_checked_at
    return or_(checked.is_(None), checked < evaluation.observed_at)


def _still_undecided(item: WaitingItem, evaluation: Evaluation) -> Sequence[ColumnElement[bool]]:
    """The item, with its status and mark, is the one that the round read, and no later round has decided."""
    mark = GithubWorkItem.attention_disposition["audit_event_id"].as_integer()
    return (_item_identity_clause(item.reservation.identity),
            mark.is_not_distinct_from(item.reservation.mark_event_id), *_as_read(item), _no_later_decision(evaluation))


async def hold_text(db: AsyncSession, evaluation: Evaluation) -> str | None:
    """Every reader gets this text, so it does not name an issue of another repository. ``None``: not held.

    ``db`` must have no pending writes: this ends the transaction.
    """
    held = project(evaluation, await reader_for(db, None), held=True)
    await db.commit()
    return held and held.text


async def store_decision(
    db: AsyncSession, item: WaitingItem, evaluation: Evaluation,
    *, source: Literal["poll", "start", "assignment", "workspace"],
) -> bool:
    """Hold the item or let it go. False: the item changed meanwhile, or a later round decided. Commits."""
    text, table = await hold_text(db, evaluation), GithubWorkItem
    not_released = table.pending_reason.is_not_distinct_from(WORKSPACE_NOT_RELEASED)
    old_text = table.dependency_hold["status_note"].as_string()
    same_text = func.coalesce(old_text, "") == (text or "")
    if text is None:
        values = {"dependency_hold": None, "status_note": case((table.status_note == old_text, None),
                                                               else_=table.status_note)}
    else:
        values = {
            "dependency_hold": {**to_json(evaluation), "source": source, "status_note": text},
            # A failed release says why the workspace is still taken, until the release succeeds.
            "status_note": case((not_released, table.status_note), else_=text),
            # With the same hold, the reason of the dispatcher stays: the item did not change.
            "pending_reason": case((or_(not_released, same_text), table.pending_reason), else_=None),
        }
    await db.commit()  # close a WAL read snapshot before the conditional write
    result = await db.execute(update(table).where(
        *_still_undecided(item, evaluation), ~refused_workspace_is_kept(),
    ).values(**values, dependency_checked_at=evaluation.observed_at,
             updated_at=case((same_text, table.updated_at), else_=datetime.utcnow()),
             ).execution_options(synchronize_session=False))
    await db.commit()
    return result.rowcount == 1


async def store_evaluation(db: AsyncSession, item: WaitingItem, evaluation: Evaluation) -> None:
    """Keep what the poll found out for a stopped item, held or not. Nothing else of it changes. Commits."""
    hold = {**to_json(evaluation), "source": "poll", "status_note": await hold_text(db, evaluation)}
    await db.execute(update(GithubWorkItem).where(*_still_undecided(item, evaluation)).values(
        dependency_hold=hold, dependency_checked_at=evaluation.observed_at,
        updated_at=GithubWorkItem.updated_at).execution_options(synchronize_session=False))
    await db.commit()


def unjudged(scope: TeamGithubScope, evaluation: Evaluation) -> Evaluation:
    """For the branch that the scope has now. What was found out about another one says nothing about it."""
    return replace(
        evaluation, target=BaseTarget(f"{scope.repo_owner}/{scope.repo_name}", None, scope.base_ref, None),
        links=replace(evaluation.links, status="unread", complete=False, blockers=(), read_at=None), results=())


async def hold_unstarted(
    db: AsyncSession, scope: TeamGithubScope, item: WaitingItem, evaluation: Evaluation,
    *, source: Literal["start", "assignment", "workspace"],
) -> bool:
    """Store the hold and give back what the item had reserved, in one transaction. False: neither happened.

    A refused workspace stores its hold also when the release fails: before the attempt is prepared, nothing else shows
    that the builder is still taken.
    """
    text = await hold_text(db, evaluation)
    hold = {**to_json(evaluation), "source": source, "status_note": text}
    return await release_unstarted(
        db, scope, item.reservation, only_if=(*_as_read(item), _no_later_decision(evaluation)),
        then=dict(dispatch_status="pending", pending_reason=None, status_note=text, dependency_hold=hold,
                  dependency_checked_at=evaluation.observed_at),
        if_kept=dict(dependency_hold=hold, dependency_checked_at=evaluation.observed_at)
        if source == "workspace" else None)


async def release_held(db: AsyncSession, scope: TeamGithubScope, item: WaitingItem, evaluation: Evaluation) -> bool:
    """Give back the reservation of an item that ``evaluation`` holds, while that is still its stored decision.

    A release that failed is tried again by the next round that holds the item. False: nothing was given back.
    """
    text = await hold_text(db, evaluation)
    if text is None or not item.reserved or github_coordination_service.hold_code():
        return False
    return await release_unstarted(
        db, scope, item.reservation,
        then=dict(dispatch_status="pending", pending_reason=None, status_note=text),
        only_if=(*_as_read(item), GithubWorkItem.dependency_hold.is_not(None),
                 GithubWorkItem.dependency_checked_at == evaluation.observed_at))
