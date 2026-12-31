"""What work items and issues without one wait for, on the pages of one reader (#2709).

It shows stored decisions and never makes one. An item is ``held`` only while its stored hold keeps the dispatcher from
starting it. A pending item without a hold says nothing, whatever the older decision for the pages says. It also names a
stopped item whose marked issue is done, and an issue that only needs its label (#2707).
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace

from sqlalchemy import Row, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import GithubApprovalRequest, GithubWorkItem, TeamGithubScope
from app.models.factory_schemas import DependencyInfo
from app.services.campaign_reading_service import StoredReading, current_targets, load_readings
from app.services.dependency_display_service import Cycle, load_cycles, load_display
from app.services.dependency_projection import Reader, project, project_cycle, project_done, project_unlabelled
from app.services.dependency_rules import Evaluation, _same_repository, from_json
from app.services.github_dispatch_service import github_dispatch_service
from app.services.issue_links_service import Blocker
from app.services.ready_list_service import has_ready_label
from app.services.work_item_states import FINISHED_STATUSES, disposition_kind


@dataclass(frozen=True)
class DoneMark:
    """A stopped item with a "waiting" mark whose issue is done."""
    evaluation: Evaluation
    blocker: Blocker
    retry_block: str | None  # the code of ``retry_eligibility``; None: it can be retried


@dataclass(frozen=True)
class WorkDependencies:
    """The decisions and cycles of every scope. ``reader`` decides what leaves it."""
    reader: Reader
    decisions: Mapping[tuple[int, int], Evaluation]  # by scope and issue number, as the keys of the cycles
    cycles: Mapping[tuple[int, int], Cycle]
    done: Mapping[int, DoneMark] = field(default_factory=dict)  # by work item
    # The labelled issues that wait for an open issue that has no ready label, no work item and no undone blocker.
    unlabelled: Mapping[tuple[int, int], Collection[Blocker]] = field(default_factory=dict)

    def _info(self, key: tuple[int, int], evaluation: Evaluation | None, *, started: bool) -> DependencyInfo | None:
        info = evaluation and project(replace(evaluation, started=started), self.reader, held=not started)
        if info and key in self.cycles:
            cycle = project_cycle(self.cycles[key], self.reader, evaluation.target)
            return info.model_copy(update={"reason": "cycle", "text": cycle.text, "cycle": cycle})
        return info

    def of_item(self, item) -> DependencyInfo | None:
        if item.dispatch_status in FINISHED_STATUSES or item.milestone_replaced_at is not None:
            return None
        key, started, evaluation = (item.scope_id, item.issue_number), item.first_brief_at is not None, None
        if item.dispatch_status == "pending" and item.dependency_hold is not None:
            evaluation = from_json(item.dependency_hold)
        elif started:
            evaluation = self.decisions.get(key)
        info = self._info(key, evaluation, started=started)
        if mark := self.done.get(item.id):
            found = project_done(mark.evaluation, mark.blocker, self.reader, mark.retry_block)
            return found.model_copy(update={"cycle": info and info.cycle})
        return info

    def of_issue(self, scope_id: int, number: int) -> DependencyInfo | None:
        """For an issue without a work item."""
        key = scope_id, number
        if waiting := self.unlabelled.get(key):
            return project_unlabelled(self.decisions[key], waiting, self.reader)
        return self._info(key, self.decisions.get(key), started=False)


def _repository(scope: Row) -> str:
    return f"{scope.repo_owner}/{scope.repo_name}".lower()


def _is_marked(item: Row) -> bool:
    return disposition_kind(item.dispatch_status, item.attention_disposition) == "waiting"


def _stored(scopes: Mapping[int, Row], item: Row) -> Evaluation | None:
    """What a poll decided about the item, without what it found out about a mark that the item no longer has."""
    evaluation = item.dependency_hold and from_json(item.dependency_hold)
    if evaluation is None or evaluation.issue[0] != _repository(scopes[item.scope_id]):
        return None
    evaluation = replace(evaluation, started=item.first_brief_at is not None)
    if _is_marked(item) and evaluation.mark_event_id == item.attention_disposition["audit_event_id"]:
        return evaluation
    return replace(evaluation, mark_event_id=None, results=tuple(
        result for result in evaluation.results if not result.from_mark))


def _done_marks(scopes: Mapping[int, Row], items: Collection[Row]) -> dict[int, DoneMark]:
    """Only what the poll found out about the mark that the item has now, and for the branch that its scope has now."""
    found = {}
    for item in items:
        evaluation = _stored(scopes, item) if item.dispatch_status == "escalated" else None
        if evaluation is None:
            continue
        blocker = next((result.blocker for result in evaluation.results if result.from_mark and result.done), None)
        if (blocker is None or evaluation.hold is not None
                or evaluation.target.branch != scopes[item.scope_id].base_ref):
            continue
        eligible = github_dispatch_service.retry_eligibility(item, pending_approval=item.pending_approval)
        found[item.id] = DoneMark(evaluation, blocker, eligible.block_code)
    return found


def _unlabelled(
    scopes: Mapping[int, Row], items: Collection[Row], readings: Mapping[tuple[int, int], StoredReading],
    decisions: Mapping[tuple[int, int], Evaluation],
) -> dict[tuple[int, int], Collection[Blocker]]:
    """From the stored readings of the campaigns. An issue that nobody has decided about yet is left out."""
    labels = {(scope_id, issue.number): set(issue.labels) if issue.state == "open" else None
              for (scope_id, _), reading in readings.items() for issue in reading.issues or ()}
    worked = {(_repository(scopes[item.scope_id]), item.issue_number) for item in items}  # by any team

    def is_ready(key: tuple[int, int]) -> bool:
        return has_ready_label(labels.get(key) or (), scopes[key[0]].dispatch_label)

    waiting = [replace(decision, started=False) for key, decision in decisions.items()
               if decision.issue not in worked and is_ready(key)]
    for item in items:
        key = item.scope_id, item.issue_number
        queued = item.dispatch_status == "pending"
        # Not every item is in a reading. A poll withdraws one without the label, but not a started or a stopped one.
        if (queued or _is_marked(item)) and (
                is_ready(key) or key not in labels and queued and item.first_brief_at is None):
            waiting += filter(None, [_stored(scopes, item)])
    waits = defaultdict(set)
    for each in waiting:
        name, number = each.issue
        issue = Blocker(name, each.target.repository_id, number, "", "open", None)
        for result in each.hold.blockers if each.hold else ():
            waits[result.blocker.number].add((result.blocker, issue))

    found = {}
    for key, names in labels.items():
        decision = decisions.get(key)
        if (names is None or decision is None or decision.issue in worked
                or replace(decision, started=False).hold is not None
                or has_ready_label(names, scopes[key[0]].dispatch_label) or scopes[key[0]].design_label in names):
            continue
        if issues := {issue for blocker, issue in waits[key[1]] if _same_repository(blocker, decision.target) is True}:
            found[key] = issues
    return found


async def load_dependencies(db: AsyncSession, reader: Reader) -> WorkDependencies:
    scope, item, request = TeamGithubScope, GithubWorkItem, GithubApprovalRequest
    scopes = {row.id: row for row in await db.execute(select(
        scope.id, scope.repo_owner, scope.repo_name, scope.base_ref, scope.dispatch_label, scope.design_label))}
    decisions = await load_display(db, scopes)
    items = (await db.execute(select(
        item.id, item.scope_id, item.issue_number, item.dispatch_status, item.attention_disposition,
        item.active_scope_revision, item.pr_number, item.first_brief_at, item.dependency_hold,
        exists().where(request.work_item_id == item.id, request.status == "pending").label("pending_approval"),
    ).where(item.scope_id.in_(scopes), item.milestone_replaced_at.is_(None),
            item.dispatch_status.not_in(FINISHED_STATUSES)))).all()
    targets = [target for target in await current_targets(db) if target.scope_id in scopes]
    readings = await load_readings(db, targets) if targets else {}
    return WorkDependencies(reader, decisions, await load_cycles(db, decisions), _done_marks(scopes, items),
                            _unlabelled(scopes, items, readings, decisions))
