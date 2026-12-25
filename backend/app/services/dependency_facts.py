"""Look up what the factory knows about the blockers of an item, for the rules in ``dependency_rules``.

This reads only the database. So it can run in the caller's transaction, also while that has the writer lock.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import GithubWorkItem, TeamGithubScope
from app.services.campaign_progress_service import IssueKey
from app.services.delivery_records import PullFacts, PullOutcome, pull_facts
from app.services.dependency_rules import BaseTarget, BlockerFacts
from app.services.issue_links_service import Blocker
from app.services.repository_identity import Aliases, aliases, has_unresolved_record
from app.services.work_item_states import FINISHED_STATUSES


@dataclass(frozen=True)
class ProofRound:
    """What one round read from GitHub. Use it only for the decisions of that round: a close can be out of date."""

    # By the current name of the repository, in lower case, and the number of the pull request.
    outcomes: Mapping[tuple[str, int], PullOutcome] = field(default_factory=dict)


async def _unfinished(db: AsyncSession, numbers: Collection[int]) -> set[IssueKey]:
    """The issues with a current work item of any team that is not finished."""
    rows = await db.execute(
        select(TeamGithubScope.repo_owner, TeamGithubScope.repo_name, GithubWorkItem.issue_number)
        .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
        .where(GithubWorkItem.issue_number.in_(numbers), GithubWorkItem.milestone_replaced_at.is_(None),
               GithubWorkItem.dispatch_status.not_in(FINISHED_STATUSES)))
    return {(f"{owner}/{name}".lower(), number) for owner, name, number in rows}


def _unresolved(issue: IssueKey, facts: PullFacts, proofs: ProofRound) -> frozenset[int]:
    """The pull requests that can still deliver the issue. A closed one can reopen, so only a new reading settles it."""
    closed_now = {pull for (repository, pull), outcome in proofs.outcomes.items()
                  if repository == issue[0] and outcome.state == "closed_unmerged"}
    return facts.candidates | (facts.closed - closed_now)


async def load_facts(
    db: AsyncSession, blockers: Collection[Blocker], target: BaseTarget, proofs: ProofRound | None = None,
) -> dict[IssueKey, BlockerFacts]:
    """The facts of every blocker. ``proofs``: what this round read, also when it is not stored.

    ``target`` is for the comparison of commits (#2996). Until then no merge is known to be in its branch.
    """
    proofs = proofs or ProofRound()
    numbers: dict[IssueKey, set[int]] = defaultdict(set)
    for blocker in blockers:
        numbers[blocker.repository, blocker.number] |= {blocker.repository_id} - {None}
    found: dict[tuple[str, int | None], Aliases] = {}
    names: dict[IssueKey, Aliases] = {}
    for issue, repository_ids in numbers.items():
        if len(repository_ids) < 2:
            key = issue[0], next(iter(repository_ids), None)
            found[key] = names[issue] = found.get(key) or await aliases(db, *key)
    unfinished = await _unfinished(db, {number for _, number in numbers})
    pulls = await pull_facts(db, {issue: each.names for issue, each in names.items()}, proofs.outcomes)
    # Two readings with different numbers: the name changed hands meanwhile, so nobody can say whose records these are.
    result = {issue: BlockerFacts(False, "none", None, frozenset(), None, repository_unresolved=True)
              for issue in numbers.keys() - names.keys()}
    for issue, each in names.items():
        facts = pulls[issue]
        # A merge with two different reports can be the newest one, so an older delivery must not decide in its place.
        newest = facts.records[0] if facts.records and not facts.conflicting else None
        unresolved = _unresolved(issue, facts, proofs)
        result[issue] = BlockerFacts(
            unfinished=any((name, issue[1]) in unfinished for name in each.names),
            delivery="none" if newest is None else "superseded" if newest.superseded else "merged",
            merge_commit_sha=newest.merge_commit_sha if newest else None,
            unresolved_pulls=unresolved,
            contained=None,
            repository_unresolved=await has_unresolved_record(db, each, issue[1]),
            link_unverified=newest is None and unresolved <= facts.unlinked)
    return result
