"""What work items and issues without one wait for, on the pages of one reader (#2709).

It shows stored decisions and never makes one. An item is ``held`` only while its stored hold keeps the dispatcher from
starting it. A pending item without a hold says nothing, whatever the older decision for the pages says.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import TeamGithubScope
from app.models.factory_schemas import DependencyInfo
from app.services.dependency_display_service import Cycle, load_cycles, load_display
from app.services.dependency_projection import Reader, project, project_cycle
from app.services.dependency_rules import Evaluation, from_json
from app.services.work_item_states import FINISHED_STATUSES


@dataclass(frozen=True)
class WorkDependencies:
    """The decisions and cycles of every scope. ``reader`` decides what leaves it."""
    reader: Reader
    decisions: Mapping[tuple[int, int], Evaluation]  # by scope and issue number, as the keys of the cycles
    cycles: Mapping[tuple[int, int], Cycle]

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
        return self._info(key, evaluation, started=started)

    def of_issue(self, scope_id: int, number: int) -> DependencyInfo | None:
        """For an issue without a work item."""
        return self._info((scope_id, number), self.decisions.get((scope_id, number)), started=False)


async def load_dependencies(db: AsyncSession, reader: Reader) -> WorkDependencies:
    decisions = await load_display(db, (await db.scalars(select(TeamGithubScope.id))).all())
    return WorkDependencies(reader, decisions, await load_cycles(db, decisions))
