"""What someone must do about the dependencies of one team, for the team summary (#2707).

``read_problems`` keeps the decisions as they are, so that one cached reading serves every reader. They name issues that
a reader may not see: only ``problems_for`` shows them.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import factory_schemas as wire
from app.services import campaign_record_service as campaigns
from app.services.dependency_projection import Reader, problems
from app.services.factory_projection_service import campaign_view, dependency_items, repository_query, work_query
from app.services.work_dependencies import WorkDependencies, load_dependencies

PROBLEM_LIMIT = 64
_FIRST = {"dependency_done": 0, "cycle": 1}
_ACTIONS = {"label_missing": "add_label", "cycle": "change_link", "blocker_cancelled": "change_link"}


@dataclass(frozen=True)
class ProblemReading:
    dependencies: WorkDependencies  # its reader sees nothing: ``problems_for`` replaces it
    repositories: Mapping[int, str]  # "owner/name" by scope
    items: Sequence  # the rows of ``dependency_items``
    issues: Sequence[tuple[int, int]]  # campaign issues without a work item, by scope and number


async def read_problems(
    db: AsyncSession, preset_id: int, scope_id: int | None = None, provider: str | None = None,
) -> ProblemReading:
    """The rows that the Work page filters: the items of the team, and the issues of its campaign without one."""
    filters = wire.WorkFilters(team_id=preset_id, scope_id=scope_id, provider=provider)
    dependencies = await load_dependencies(db, Reader(frozenset()))
    items = await dependency_items(db, work_query(filters))
    scopes = (await db.scalars(repository_query(wire.FactoryFilters(team_id=preset_id, scope_id=scope_id)))).all()
    ids = {f"{scope.repo_owner}/{scope.repo_name}".lower(): scope.id for scope in scopes}
    issues = []
    campaign = await campaigns.current(db, preset_id) if scopes and provider is None else None
    if campaign is not None:
        # "queued" spares the list of these issues with their lanes, which the summary does not show.
        view = await campaign_view(db, filters.model_copy(update={"category": "queued"}), campaign, scopes)
        if campaign.status != "finished":  # it can have finished meanwhile
            issues = sorted((ids[repo], number) for (repo, number), group in view.groups.items()
                            if group == "not_started")
    return ProblemReading(
        dependencies, {scope.id: f"{scope.repo_owner}/{scope.repo_name}" for scope in scopes}, items, issues)


def problems_for(reading: ProblemReading, reader: Reader) -> tuple[list[wire.DependencyProblem], int]:
    """The first entries as this reader may see them, and the number of all."""
    dependencies = replace(reading.dependencies, reader=reader)
    answers = [((item.scope_id, item.issue_number), item.id, dependencies.of_item(item)) for item in reading.items]
    answers += [(key, None, dependencies.of_issue(*key)) for key in reading.issues]
    found, cycles = [], set()
    for key, item_id, info in sorted(answers, key=lambda answer: answer[0]):
        repository = reading.repositories[key[0]]
        for reason, blocker in problems(info):
            numbers, text, action = [key[1]], blocker.text if blocker else info.text, _ACTIONS.get(reason)
            if reason == "cycle":
                cycle = dependencies.cycles[key].issues
                if cycle in cycles:
                    continue
                cycles.add(cycle)
                # A number says nothing without its repository, so the others are only in the text.
                numbers = [issue.number for issue in info.cycle.issues
                           if issue.repository == repository.lower()] or numbers
                text = info.cycle.text
            elif reason == "dependency_done" and dependencies.done[item_id].retry_block is None:
                action = "retry"
            found.append(wire.DependencyProblem(
                scope_id=key[0], repository=repository, reason=reason, issue_numbers=numbers,
                work_item_id=None if reason == "cycle" else item_id, blocker=blocker, text=text, action=action))
    found.sort(key=lambda entry: _FIRST.get(entry.reason, len(_FIRST)))
    return found[:PROBLEM_LIMIT], len(found)
