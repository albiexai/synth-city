"""Record and project deliberate dispatch dispositions without changing the attempt state."""

import re
from datetime import datetime

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.database import FactoryAuditEvent, GithubWorkItem, GithubWorkspace, TeamGithubScope
from app.models.schemas import (
    DeferredWorkItemDisplay,
    DeferredWorkItemRepository,
    SplitWorkItemDisplay,
    SplitWorkItemRequest,
    WaitingWorkItemDisplay,
    WorkItemDisplayState,
    WorkItemDispositionCleared,
    WorkItemDispositionRequest,
    WorkItemDispositionResult,
)
from app.services import factory_audit_service as audit
from app.services.work_item_states import DISPOSITION_STATUSES, DONE_STATUSES, disposition_kind


# The same owner and name rules as the factory reads, applied to a stored issue reference.
REPOSITORY_PATH = r"([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)/([A-Za-z0-9_.-]{1,100})"
ISSUE_URL = re.compile(rf"https://github\.com/{REPOSITORY_PATH}/issues/([0-9]+)")


def recorded_issue_repository(issue_url: str | None, number: int) -> tuple[str, str] | None:
    """The owner and name that a stored issue URL gives, or None when the URL does not prove them for this issue.

    A scope can move to another repository, so a deferred item names the repository that its own issue URL records."""
    match = ISSUE_URL.fullmatch(issue_url or "")
    if match is None or int(match.group(3)) != number or match.group(2) in (".", ".."):
        return None
    return match.group(1), match.group(2)


def deferral_facts():
    """The audit event that records a work item ended by a milestone move. The Milestone moves view reads the same facts."""
    return (
        FactoryAuditEvent.event_kind == "stopped_work_item_ended",
        FactoryAuditEvent.source == "github_end_stopped_item_service.end_stopped_item",
        FactoryAuditEvent.action_outcome == "applied",
        FactoryAuditEvent.after_values["outcome"].as_string() == "deferred",
    )


def deferred_condition():
    """A cancelled item that a milestone move ended, while it is the newest item of its issue (#1937).

    A deferral is not a stored mark: the applied end-stopped audit event is the record, and it names the target."""
    item, later = GithubWorkItem, aliased(GithubWorkItem)
    ended = select(FactoryAuditEvent.id).where(
        FactoryAuditEvent.item_id == item.id, *deferral_facts()).correlate(item).exists()
    superseded = select(later.id).where(
        later.issue_number == item.issue_number,
        func.lower(later.issue_url) == func.lower(item.issue_url), later.id > item.id).correlate(item).exists()
    return and_(item.dispatch_status == "cancelled", ended, ~superseded)


def disposition_condition(kind: str | None = None):
    """Match only current rows whose explicit disposition applies to their lifecycle state."""
    if kind == "deferred":
        return deferred_condition()
    item = GithubWorkItem
    stored_kind = item.attention_disposition["kind"].as_string()
    states = DISPOSITION_STATUSES.items() if kind is None else [(kind, DISPOSITION_STATUSES[kind])]
    return and_(
        item.milestone_replaced_at.is_(None),
        item.attention_disposition.is_not(None),
        or_(*(and_(stored_kind == mark, item.dispatch_status.in_(statuses)) for mark, statuses in states)).is_(True),
    )


def pending_dispatch_allowed():
    """A pending hold becomes dispatch-eligible when its repository dependency is delivered."""
    item = GithubWorkItem
    dependency = aliased(GithubWorkItem)
    scope = aliased(TeamGithubScope)
    dependency_scope = aliased(TeamGithubScope)
    delivered = select(dependency.id).join(
        dependency_scope, dependency_scope.id == dependency.scope_id,
    ).join(scope, scope.id == item.scope_id).where(
        dependency.issue_number == item.attention_disposition["dependency_issue_number"].as_integer(),
        dependency.milestone_replaced_at.is_(None),
        dependency.dispatch_status.in_(DONE_STATUSES),
        func.lower(scope.repo_owner) == func.lower(dependency_scope.repo_owner),
        func.lower(scope.repo_name) == func.lower(dependency_scope.repo_name),
    ).correlate(item).exists()
    return and_(
        item.milestone_replaced_at.is_(None),
        or_(~disposition_condition("waiting"), delivered),
    )


def dependency_dispatch_allowed():
    """No dependency holds the item. The links of one that has started stop nothing, but its mark does.

    A mark whose issue could not be read has no result in the hold, so this looks for the mark itself."""
    item = GithubWorkItem
    return and_(item.milestone_replaced_at.is_(None), or_(
        item.dependency_hold.is_(None),
        and_(item.first_brief_at.is_not(None), item.dependency_hold["mark_event_id"].as_integer().is_(None))))


async def load_deferred_displays(db: AsyncSession, items) -> dict[int, DeferredWorkItemDisplay]:
    """The move of each deferred item in one query. The newest applied event names the target milestone."""
    ids = [item.id for item in items if item.dispatch_status == "cancelled"]
    if not ids:
        return {}
    rows = await db.execute(
        select(GithubWorkItem.id, GithubWorkItem.issue_url, GithubWorkItem.issue_number, FactoryAuditEvent.after_values)
        .join(FactoryAuditEvent, FactoryAuditEvent.item_id == GithubWorkItem.id)
        .where(GithubWorkItem.id.in_(ids), deferred_condition(), *deferral_facts())
        .order_by(FactoryAuditEvent.id))
    displays = {}
    for item_id, issue_url, issue_number, after in rows:
        target = (after or {}).get("target_milestone")
        recorded = recorded_issue_repository(issue_url, issue_number)
        displays[item_id] = DeferredWorkItemDisplay(
            target_milestone=target if isinstance(target, str) and target else None,
            repository=DeferredWorkItemRepository(owner=recorded[0], name=recorded[1]) if recorded else None)
    return displays


async def load_display_states(db: AsyncSession, items) -> dict[int, WorkItemDisplayState]:
    """Resolve split parts in one bulk query, including parts routed to another team in the same repository."""
    marks = {
        item.id: item for item in items
        if item.milestone_replaced_at is None and disposition_kind(item.dispatch_status, item.attention_disposition)
    }
    split = [item for item in marks.values() if item.attention_disposition["kind"] == "split"]
    repos_by_scope, merged = {}, set()
    if split:
        owner = func.lower(TeamGithubScope.repo_owner)
        name = func.lower(TeamGithubScope.repo_name)
        scopes = await db.execute(select(TeamGithubScope.id, owner, name).where(
            TeamGithubScope.id.in_({item.scope_id for item in split})))
        repos_by_scope = {scope_id: (repo_owner, repo_name) for scope_id, repo_owner, repo_name in scopes}
        numbers_by_repo = {}
        for item in split:
            repo = repos_by_scope[item.scope_id]
            numbers_by_repo.setdefault(repo, set()).update(item.attention_disposition["part_issue_numbers"])
        repo_filters = [and_(owner == repo_owner, name == repo_name, GithubWorkItem.issue_number.in_(numbers))
                        for (repo_owner, repo_name), numbers in numbers_by_repo.items()]
        merged = set((await db.execute(select(owner, name, GithubWorkItem.issue_number).join_from(
            GithubWorkItem, TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id,
        ).where(GithubWorkItem.dispatch_status == "merged", GithubWorkItem.milestone_replaced_at.is_(None),
                or_(*repo_filters)))).all())

    displays = {}
    for item in marks.values():
        mark = item.attention_disposition
        if mark["kind"] == "waiting":
            displays[item.id] = WaitingWorkItemDisplay(dependency_issue_number=mark["dependency_issue_number"])
            continue
        parts = mark["part_issue_numbers"]
        repo = repos_by_scope[item.scope_id]
        merged_count = sum((*repo, number) in merged for number in parts)
        displays[item.id] = SplitWorkItemDisplay(
            part_issue_numbers=parts, merged_count=merged_count, total_count=len(parts),
            ready_to_end=merged_count == len(parts),
        )
    return displays


async def _lock_item(db: AsyncSession, scope_id: int, work_item_id: int) -> GithubWorkItem:
    """Take the writer lock before inspecting the current lifecycle and lease."""
    from app.services.github_coordination_service import CoordinationError

    result = await db.execute(update(GithubWorkItem).where(
        GithubWorkItem.id == work_item_id, GithubWorkItem.scope_id == scope_id,
        GithubWorkItem.milestone_replaced_at.is_(None),
    ).values(updated_at=GithubWorkItem.updated_at).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        raise CoordinationError("work_item_not_found", 404)
    return await db.get(GithubWorkItem, work_item_id, populate_existing=True)


async def record_disposition(
    db: AsyncSession, *, scope_id: int, work_item_id: int, request: WorkItemDispositionRequest, actor: dict,
    links_hold: bool = False,
) -> WorkItemDispositionResult:
    """``links_hold``: GitHub's links hold pending work, so a pending item takes no new "waiting" mark (DP-D17)."""
    from app.services.github_coordination_service import CoordinationError

    reason = audit.sanitize_reason(request.reason.strip())
    if not reason:
        raise CoordinationError("disposition_reason_required", 422)
    mark = {"kind": request.kind, "reason": reason}
    if isinstance(request, SplitWorkItemRequest):
        parts = sorted(set(request.part_issue_numbers))
        if len(parts) != len(request.part_issue_numbers):
            raise CoordinationError("duplicate_split_part", 422)
        mark["part_issue_numbers"] = parts
        references = parts
    else:
        mark["dependency_issue_number"] = request.dependency_issue_number
        references = [request.dependency_issue_number]

    item = await _lock_item(db, scope_id, work_item_id)
    if item.issue_number in references:
        raise CoordinationError("self_referential_disposition", 422)
    if item.dispatch_status not in DISPOSITION_STATUSES[request.kind]:
        raise CoordinationError("disposition_invalid_work_item_state")
    current = item.attention_disposition or {}
    event_id = current.get("audit_event_id")
    is_new = current != {**mark, "audit_event_id": event_id}
    if links_hold and is_new and item.dispatch_status == "pending":
        if item.first_brief_at is not None:
            raise CoordinationError("disposition_invalid_work_item_state")
        [blocker] = references
        raise CoordinationError("use_blocked_by_link", message=(
            f"This item has not started. Open issue #{item.issue_number} on GitHub and add 'blocked by #{blocker}'. "
            f"The factory holds it until #{blocker} is delivered."))
    if item.retry_requested_at is not None or await db.scalar(
        select(GithubWorkspace.id).where(GithubWorkspace.leased_item_id == work_item_id).limit(1)
    ) is not None:
        raise CoordinationError("disposition_work_item_reserved")

    if is_new:
        now = datetime.utcnow()
        event = await audit.record_event(
            db, event_kind="work_item_disposition", source="github_coordination.work_item_disposition",
            occurred_at=now, actor=actor, scope_id=scope_id, item_id=work_item_id,
            action_outcome="applied", sanitized_reason=reason,
            before_values={"kind": current.get("kind")},
            after_values={"kind": request.kind, "status_note": ", ".join(f"#{number}" for number in references)},
        )
        event_id = event.id
        item.attention_disposition = {**mark, "audit_event_id": event_id}
        item.updated_at = now
    display_state = (await load_display_states(db, [item]))[work_item_id]
    await db.commit()
    return WorkItemDispositionResult(display_state=display_state, audit_event_id=event_id)


async def clear_disposition(
    db: AsyncSession, *, scope_id: int, work_item_id: int, reason: str, actor: dict,
) -> WorkItemDispositionCleared:
    """Take the mark away from a pending or stopped item. It starts nothing and releases nothing."""
    from app.services.github_coordination_service import CoordinationError

    reason = audit.sanitize_reason(reason.strip())
    if not reason:
        raise CoordinationError("disposition_reason_required", 422)
    item = await _lock_item(db, scope_id, work_item_id)
    if item.attention_disposition is None:
        await db.commit()
        return WorkItemDispositionCleared(cleared=False)
    if item.dispatch_status not in DISPOSITION_STATUSES["waiting"]:
        raise CoordinationError("disposition_invalid_work_item_state")  # a start still compares its mark
    now = datetime.utcnow()
    event = await audit.record_event(
        db, event_kind="work_item_disposition", source="github_coordination.work_item_disposition",
        occurred_at=now, actor=actor, scope_id=scope_id, item_id=work_item_id,
        action_outcome="applied", sanitized_reason=reason,
        before_values={"kind": item.attention_disposition.get("kind")}, after_values={"kind": None},
    )
    item.attention_disposition = None
    if item.dispatch_status != "pending":  # the poll decides again only for a pending item
        item.dependency_hold = item.dependency_checked_at = None
    item.updated_at = now
    await db.commit()
    return WorkItemDispositionCleared(cleared=True, audit_event_id=event.id)
