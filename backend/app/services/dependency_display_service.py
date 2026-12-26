"""Store what each unfinished issue of a campaign waits for, for the pages only (#2693).

An issue without a work item has no hold, and a team that is off has no poll. So the reading job decides for them too,
with the rules of the poll, from stored links that can be ten minutes old. **Such a decision never starts or holds an
item.** An issue without a decision is not known yet. That is never the same as "waits for nothing".
"""
from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import DependencyDisplayDecision, GithubWorkItem, TeamGithubScope
from app.services.campaign_progress_service import IssueKey
from app.services.dependency_facts import ROUND_REQUESTS, RequestRoom, _read_token, load_facts, prove, read_target
from app.services.dependency_rules import BaseTarget, Evaluation, evaluate, find_cycles, from_json, to_json
from app.services.github_app_auth_service import GithubAppAuthError
from app.services.github_client import GithubClient
from app.services.github_rate_limit_service import github_rate_limit_service
from app.services.issue_links_service import Blocker, load_links
from app.services.work_item_states import FINISHED_STATUSES, is_done

logger = logging.getLogger(__name__)

DISPLAY_INTERVAL = timedelta(minutes=10)  # a merge, or a new head of the branch, changes no link
# No issue has this number: the row holds the start of the newest round that stored for its scope. It outlives the rows
# that a round drops, and it is there for an issue that never had one. No scope matches its value, so reads leave it out.
NEWEST_ROUND = 0
_NEWEST_ROUND_VALUE = {"issue": ["", NEWEST_ROUND], "base_ref": None}


@dataclass(frozen=True)
class Cycle:
    """Issues that wait for each other. It can name issues that a reader may not see: use ``project_cycle``."""
    issues: tuple[IssueKey, ...]
    # For each issue what GitHub said about it as a blocker, with its repository's number: a name can be taken over.
    links: tuple[frozenset[Blocker], ...]


@dataclass(frozen=True)
class _Round:
    started_at: datetime
    work: tuple  # what it decided about
    complete: bool  # GitHub was asked for everything that was missing


async def _unfinished(db: AsyncSession, scope_id: int, open_issues: Mapping[int, bool]) -> dict[int, bool]:
    """The open issues and those with an unfinished work item. The value: has it started.

    A delivered issue that merely stayed open is finished. A reopened one is not (rule 2a), and keeps its delivered row.
    """
    rows = (await db.execute(select(
        GithubWorkItem.issue_number, GithubWorkItem.dispatch_status, GithubWorkItem.first_brief_at,
    ).where(GithubWorkItem.scope_id == scope_id, GithubWorkItem.milestone_replaced_at.is_(None)))).all()
    delivered = {row.issue_number for row in rows if is_done(row.dispatch_status)}
    return {number: False for number, reopened in open_issues.items() if reopened or number not in delivered} | {
        row.issue_number: row.first_brief_at is not None
        for row in rows if row.dispatch_status not in FINISHED_STATUSES}


def _was_cut_off(evaluation: Evaluation) -> bool:
    """Whether a proof is missing that GitHub was not asked for. Read it only when the round ended early."""
    return any(result.reason in ("merge_unproven", "repository_unresolved") and result.unproven is None
               and not result.link_unverified for result in evaluation.results)


async def _store(
    db: AsyncSession, scope: TeamGithubScope, decisions: Collection[Evaluation], unfinished: Collection[int],
    *, observed_at: datetime,
) -> None:
    """Replace the older decisions, and drop those of issues that are finished. Commits.

    It does nothing when the scope has another repository or base branch than the round read, or when a round that
    started later has stored.
    """
    table = DependencyDisplayDecision
    # A write, so that the scope stays as it is until the commit, on both databases.
    same_scope = await db.execute(update(TeamGithubScope).where(
        TeamGithubScope.id == scope.id, TeamGithubScope.repo_owner == scope.repo_owner,
        TeamGithubScope.repo_name == scope.repo_name, TeamGithubScope.base_ref == scope.base_ref,
    ).values(id=TeamGithubScope.id).execution_options(synchronize_session=False))
    if same_scope.rowcount:
        insert = postgres_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
        statement = insert(table.__table__)
        upsert = statement.on_conflict_do_update(
            index_elements=["scope_id", "issue_number"],
            set_={name: statement.excluded[name] for name in ("evaluation", "observed_at")},
            where=table.observed_at < statement.excluded.observed_at,
        )
        # A row comes back only when the mark moved, on every driver. The same conditions on the decisions' rows are
        # for rows from before the mark.
        moved = await db.scalar(upsert.returning(table.issue_number), {
            "scope_id": scope.id, "issue_number": NEWEST_ROUND, "observed_at": observed_at,
            "evaluation": _NEWEST_ROUND_VALUE})
        if moved is not None:
            if decisions:
                await db.execute(upsert, [{
                    "scope_id": scope.id, "issue_number": decision.issue[1], "observed_at": observed_at,
                    "evaluation": {**to_json(decision), "base_ref": scope.base_ref},
                } for decision in decisions])
            await db.execute(delete(table).where(
                table.scope_id == scope.id, table.issue_number.not_in([NEWEST_ROUND, *unfinished]),
                table.observed_at < observed_at,
            ).execution_options(synchronize_session=False))
    await db.commit()


async def load_display(db: AsyncSession, scope_ids: Collection[int]) -> dict[tuple[int, int], Evaluation]:
    """The decisions by scope and issue number, for display only. An issue that is not in the answer is not known.

    A decision for another repository or base branch than the scope has now is left out.
    """
    table = DependencyDisplayDecision
    rows = await db.execute(select(
        table.scope_id, table.issue_number, table.evaluation, TeamGithubScope.repo_owner, TeamGithubScope.repo_name,
        TeamGithubScope.base_ref,
    ).join(TeamGithubScope, TeamGithubScope.id == table.scope_id).where(table.scope_id.in_(set(scope_ids))))
    return {(scope_id, number): from_json(value) for scope_id, number, value, owner, name, base_ref in rows
            if (value["issue"][0], value["base_ref"]) == (f"{owner}/{name}".lower(), base_ref)}


async def load_cycles(
    db: AsyncSession, shown_decisions: Mapping[tuple[int, int], Evaluation],
) -> dict[tuple[int, int], Cycle]:
    """The cycle of each issue that is in one, by scope and issue number, for display only.

    A cycle can go through the repository of another team. So ``shown_decisions`` has those of every scope.
    """
    decisions = dict(shown_decisions)
    item = GithubWorkItem
    for row in await db.execute(select(
        item.scope_id, item.issue_number, item.first_brief_at, item.dependency_hold, item.dependency_checked_at,
        TeamGithubScope.repo_owner, TeamGithubScope.repo_name,
    ).join(TeamGithubScope, TeamGithubScope.id == item.scope_id).where(
        item.dependency_checked_at.is_not(None), item.milestone_replaced_at.is_(None),
        item.dispatch_status.not_in(FINISHED_STATUSES),
    )):
        key = row.scope_id, row.issue_number
        shown = decisions.get(key)
        if shown is not None and shown.observed_at >= row.dependency_checked_at:
            continue
        if row.dependency_hold is not None:
            held = from_json(row.dependency_hold)
            # A poll that could not read the links knows less than the older decision.
            if held.issue[0] == f"{row.repo_owner}/{row.repo_name}".lower() and held.links.status == "read":
                decisions[key] = held
        elif row.first_brief_at is None:  # the links of a started item do not hold it, so nothing follows for them
            decisions.pop(key, None)

    # GitHub gives a blocker the present name of its repository, and a scope can still have the old one.
    names: dict[int, str] = {}
    for decision in decisions.values():
        if (number := decision.target.repository_id) is not None:
            names[number] = min(decision.issue[0], names.get(number, decision.issue[0]))
    edges, links, issues = defaultdict(set), defaultdict(set), {}
    for key, decision in decisions.items():
        issues[key] = issue = names.get(decision.target.repository_id, decision.issue[0]), decision.issue[1]
        for result in decision.results:
            if not result.done:
                blocker = result.blocker
                blocks = names.get(blocker.repository_id, blocker.repository), blocker.number
                edges[issue].add(blocks)
                links[blocks].add(blocker)
    cycles = {}
    for cycle in find_cycles(edges):  # one object for all members: a copy for each would grow with the square
        cycles |= dict.fromkeys(cycle, Cycle(cycle, tuple(frozenset(links[each]) for each in cycle)))
    return {key: cycles[issue] for key, issue in issues.items() if issue in cycles}


class DependencyDisplay:
    """The rounds of one reading job. ``reserve``: the part of a credential's quota that stays for dispatch."""

    def __init__(self, *, clock: Callable[[], datetime], interval: timedelta, reserve: float):
        self._clock, self._interval, self._reserve = clock, interval, reserve
        self._last: dict[int, _Round] = {}
        self._turns: dict[int, IssueKey] = {}  # not those of the poll: a page never moves the turn of a waiting item

    async def refresh(self, client, sessions, open_issues: Mapping[int, Mapping[int, bool]]) -> None:
        """Decide for the unfinished issues of these scopes. ``open_issues``: by number, whether it was reopened."""
        for scope_id in sorted(open_issues):
            try:
                async with sessions() as db:
                    await self._decide(db, client, scope_id, open_issues[scope_id])
            except Exception as error:  # noqa: BLE001  (one scope never stops the others; its text is never logged)
                logger.warning("Display decisions unavailable for scope %s: %s", scope_id, type(error).__name__)

    def _is_due(self, scope_id: int, started_at: datetime, work: tuple) -> bool:
        last = self._last.get(scope_id)
        if last is None:
            return True
        changed = not last.complete or last.work != work
        return started_at >= last.started_at + (self._interval if changed else DISPLAY_INTERVAL)

    async def _room(self, client, scope: TeamGithubScope) -> RequestRoom:
        """The limit of a round, or less when it would touch the reserve. The test instance's client sends nothing."""
        if not isinstance(client, GithubClient):
            return RequestRoom()
        try:
            token = await _read_token(scope)
        except (GithubAppAuthError, ValueError):
            return RequestRoom()  # the round finds the same, and says so in its decisions
        quota = github_rate_limit_service.quota(client._headers(token).get("Authorization"))
        spare = ROUND_REQUESTS if quota is None else quota.remaining - int(quota.limit * self._reserve)
        return RequestRoom(min(ROUND_REQUESTS, max(0, spare)))

    async def _decide(self, db: AsyncSession, client, scope_id: int, open_issues: Mapping[int, bool]) -> None:
        # Its start orders the rounds: new facts can change a decision while the links stay the same.
        started_at = self._clock().astimezone(timezone.utc).replace(tzinfo=None)
        scope = await db.get(TeamGithubScope, scope_id, populate_existing=True)
        if scope is None:
            return
        repository = f"{scope.repo_owner}/{scope.repo_name}"
        unfinished = await _unfinished(db, scope_id, open_issues)
        links = {number: stored.links for number, stored in (await load_links(db, repository, unfinished)).items()}
        await db.commit()
        work = (repository, scope.base_ref, unfinished,
                {number: replace(value, read_at=None) for number, value in links.items()})
        if not self._is_due(scope_id, started_at, work):
            return
        blockers = {blocker for value in links.values() for blocker in value.blockers}
        target, proofs, complete = BaseTarget(repository, None, scope.base_ref, None), None, True
        if blockers:
            room = await self._room(client, scope)
            target = await read_target(db, client, scope, room=room)
            proofs = await prove(db, client, scope, blockers, target, room=room, turns=self._turns)
            complete = room.ended is None and target.head_sha is not None
        # After the requests: a merge or new work can have come meanwhile.
        facts = await load_facts(db, blockers, target, proofs)
        decisions = [evaluate(value.issue, target, value, None, facts, started=unfinished[number],
                              observed_at=started_at) for number, value in links.items()]
        if blockers and room.ended:  # what was not asked keeps its older decision, and is asked by a later round
            decisions = [decision for decision in decisions if not _was_cut_off(decision)]
        await db.commit()
        await _store(db, scope, decisions, unfinished, observed_at=started_at)
        self._last[scope_id] = _Round(started_at, work, complete)
