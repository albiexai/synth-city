"""Look up what the factory knows about the blockers of an item, for the rules in ``dependency_rules``.

``load_facts`` reads only the database. So it can run in the caller's transaction, also while that has the writer lock.
``read_target`` and ``prove`` ask GitHub. They commit the caller's session first, so no request runs in a transaction.
"""
from __future__ import annotations

import logging
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Literal

import httpx
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import GithubWorkItem, TeamGithubScope
from app.services.campaign_progress_service import IssueKey
from app.services.closing_evidence import BATCH, read_closing
from app.services.delivery_records import PullFacts, PullOutcome, pull_facts, read_pull_outcome, store_pull_outcome
from app.services.dependency_rules import BaseTarget, BlockerFacts, HoldReason, Unproven, judge
from app.services.factory_audit_service import AuditWriteError, commit_sha
from app.services.github_app_auth_service import GithubAppAuthError
from app.services.github_client import GithubClient, GithubClientResponseError
from app.services.github_rate_limit_service import GithubRateLimited
from app.services.issue_links_service import Blocker
from app.services.repository_identity import Aliases, aliases, checked_number, has_unresolved_record
from app.services.work_item_states import FINISHED_STATUSES

logger = logging.getLogger(__name__)

ROUND_REQUESTS = 50  # of one scope in one round, for ``read_target`` and ``prove`` together
_MOST_COMPARED = 10_000
_UNREADABLE = (GithubClientResponseError, httpx.HTTPError)
# Is the first commit in the second one? Commits never change, so an answer is final. The oldest one is first.
_COMPARED: dict[tuple[int | str, str, str], bool] = {}
_NEXT: dict[int, IssueKey] = {}  # the blocker with which the next round of a scope starts


class RoundOver(Exception):
    """This round sends no more requests."""


@dataclass
class RequestRoom:
    """The requests that one scope can still send in this round. Each one is counted directly before it is sent.

    Make one for each round, and give it to ``read_target`` and to ``prove``. They have no allowance of their own.
    """

    left: int = ROUND_REQUESTS
    ended: Literal["limit", "refused", "network"] | None = None
    asked: bool = False  # an earlier blocker of this round used a request

    def take(self) -> None:
        if self.ended is None and self.left == 0:
            self.ended = "limit"
        if self.ended:
            raise RoundOver
        self.left -= 1


class _CountedClient:
    """The client of one round. Every call goes through here, so that no request is forgotten."""

    def __init__(self, client: GithubClient, room: RequestRoom):
        self._client, self.room = client, room

    def __getattr__(self, name: str):
        async def send(*args, **options):
            if name == "resolve_repository":
                options["before_request"] = self.room.take  # it sends a second request after a redirect
            else:
                self.room.take()
            try:
                return await getattr(self._client, name)(*args, **options)
            except GithubRateLimited:
                self.room.ended = "refused"
                raise RoundOver from None
            except httpx.TransportError:
                self.room.ended = "network"  # do not wait for the time limit of every other request too
                raise
        return send


@dataclass(frozen=True)
class ProofRound:
    """What one round read from GitHub. Use it only for the decisions of that round: a close can be out of date."""

    # By the current name of the repository, in lower case, and the number of the pull request.
    outcomes: Mapping[tuple[str, int], PullOutcome] = field(default_factory=dict)
    repository_ids: Mapping[str, int] = field(default_factory=dict)
    unproven: Mapping[IssueKey, Unproven] = field(default_factory=dict)
    # The merge commits of an issue that this factory did not deliver. An issue is here only when it was read to its end.
    closing: Mapping[IssueKey, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class _Known:
    facts: BlockerFacts
    pulls: PullFacts | None = None  # None: nobody can say whose records these are


def _pair(target: BaseTarget, merge_sha: str) -> tuple[int | str, str, str]:
    return target.repository_id or target.repository.lower(), merge_sha, target.head_sha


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


async def _look_up(
    db: AsyncSession, blockers: Collection[Blocker], target: BaseTarget, proofs: ProofRound,
) -> dict[IssueKey, _Known]:
    numbers: dict[IssueKey, set[int]] = defaultdict(set)
    current: dict[str, int | None] = {}  # for the blockers that came without a number
    for blocker in blockers:
        name, number = blocker.repository, blocker.repository_id
        if number is None:
            if name not in current:
                current[name] = proofs.repository_ids.get(name) or await checked_number(db, name)
            number = current[name]
        numbers[name, blocker.number] |= {number} - {None}
    found: dict[tuple[str, int | None], Aliases] = {}
    names: dict[IssueKey, Aliases] = {}
    for issue, repository_ids in numbers.items():
        if len(repository_ids) < 2:
            key = issue[0], next(iter(repository_ids), None)
            found[key] = names[issue] = found.get(key) or await aliases(db, *key)
    unfinished = await _unfinished(db, {number for _, number in numbers})
    pulls = await pull_facts(db, {issue: each.names for issue, each in names.items()}, proofs.outcomes)
    # Two readings with different numbers: the name changed hands meanwhile, so nobody can say whose records these are.
    result = {issue: _Known(BlockerFacts(False, "none", None, frozenset(), None, repository_unresolved=True))
              for issue in numbers.keys() - names.keys()}
    for issue, each in names.items():
        facts = pulls[issue]
        newest = facts.records[0] if facts.records and not facts.undecided else None
        merge_sha = newest.merge_commit_sha if newest else None
        unresolved = _unresolved(issue, facts, proofs)
        closing = proofs.closing.get(issue)
        result[issue] = _Known(BlockerFacts(
            unfinished=any((name, issue[1]) in unfinished for name in each.names),
            delivery="none" if newest is None else "superseded" if newest.superseded else "merged",
            merge_commit_sha=merge_sha,
            unresolved_pulls=unresolved,
            contained=_COMPARED.get(_pair(target, merge_sha)) if merge_sha and target.head_sha else None,
            repository_unresolved=await has_unresolved_record(db, each, issue[1]),
            link_unverified=newest is None and bool(unresolved) and unresolved <= facts.unlinked,
            repository_id=next(iter(numbers[issue]), None),
            unproven=proofs.unproven.get(issue),
            closing=None if closing is None else tuple(
                (sha, _COMPARED.get(_pair(target, sha)) if target.head_sha else None) for sha in closing)), facts)
    return result


async def load_facts(
    db: AsyncSession, blockers: Collection[Blocker], target: BaseTarget, proofs: ProofRound | None = None,
) -> dict[IssueKey, BlockerFacts]:
    """The facts of every blocker. ``proofs``: what this round read, also when it is not stored."""
    found = await _look_up(db, blockers, target, proofs or ProofRound())
    return {issue: known.facts for issue, known in found.items()}


async def _read_token(scope: TeamGithubScope) -> str | None:
    """The read credential of the scope whose item waits, for every repository. ``None``: the client's own one."""
    from app.services.github_approval_service import github_approval_service

    return await github_approval_service.github_read_token(scope)


async def _read_number(github: _CountedClient, repository: str, token: str | None) -> int | None:
    try:
        found = await github.resolve_repository(*repository.split("/"), token=token)
    except _UNREADABLE:
        return None
    return found[0] if found else None


async def read_target(
    db: AsyncSession, client: GithubClient, scope: TeamGithubScope, *, room: RequestRoom, base_ref: str | None = None,
) -> BaseTarget:
    """The branch from which the items of the scope start, and its head now. What could not be read is ``None``.

    ``db`` must have no pending writes: this commits.
    """
    from app.services.github_verification_service import github_verification_service

    github = _CountedClient(client, room)
    repository, branch, head = f"{scope.repo_owner}/{scope.repo_name}", base_ref or scope.base_ref, None
    number = await checked_number(db, repository)
    await db.commit()
    try:
        token = await _read_token(scope)
        if number is None:
            number = await _read_number(github, repository, token)
        branch = await github_verification_service.normalize_base_ref(scope, github, token=token, base_ref=base_ref)
        answer = await github.get_ref(scope.repo_owner, scope.repo_name, branch, token=token) or {}
        commit = answer.get("object")
        if answer.get("ref") == f"refs/heads/{branch}" and isinstance(commit, dict) and commit.get("type") == "commit":
            head = commit_sha(commit.get("sha"))
    except (*_UNREADABLE, GithubAppAuthError, ValueError, RoundOver) as error:
        logger.info("The base branch of scope %s could not be read: %s", scope.id, type(error).__name__)
    return BaseTarget(repository, number, branch, head)


def _reasons(blockers: Collection[Blocker], known: _Known, target: BaseTarget) -> set[HoldReason | None]:
    """The results for one issue that a reading can change. Empty: nothing on GitHub can release it."""
    judged = [judge(blocker, known.facts, target) for blocker in blockers] if known.pulls else []
    return {reason for rule, reason, _ in judged if rule not in ("2", "2a") and reason != "blocker_cancelled"}


def _pulls_to_read(issue: IssueKey, known: _Known, reasons: set[HoldReason | None], proofs: ProofRound) -> list[int]:
    """The pull requests without a known outcome, each closed one, and a merge whose commit decides but is not known."""
    pulls = known.pulls
    unread = (pulls.candidates - pulls.unlinked - pulls.undecided) | pulls.closed
    if "merge_unproven" in reasons and known.facts.delivery != "none" and known.facts.merge_commit_sha is None:
        unread |= {pulls.records[0].pr_number}
    return sorted(pull for pull in unread if (issue[0], pull) not in proofs.outcomes)


def _asks_closing(blockers: Collection[Blocker], known: _Known, target: BaseTarget) -> bool:
    """Whether only the pull requests of others are missing: they are read, or they are compared."""
    return known.pulls is not None and any(
        judge(blocker, known.facts, target)[:2] == ("4", "merge_unproven") for blocker in blockers)


async def _is_contained(
    github: _CountedClient, token: str | None, target: BaseTarget, merge_sha: str,
) -> bool | None:
    """Whether the merge is in the head of the target. ``None``: that could not be read."""
    try:
        if target.head_sha is None:
            raise GithubClientResponseError("The head of the branch is not known")
        key = _pair(target, merge_sha)
        if key not in _COMPARED:
            _COMPARED[key] = await github.is_commit_ancestor(
                *target.repository.split("/"), merge_sha, target.head_sha, token=token)
        contained = _COMPARED[key]
    except _UNREADABLE:
        return None
    while len(_COMPARED) > _MOST_COMPARED:
        del _COMPARED[next(iter(_COMPARED))]
    return contained


async def _read_batch(
    github: _CountedClient, token: str | None, issues: list[IssueKey], target: BaseTarget, proofs: ProofRound,
) -> None:
    """Read the pull requests of at most ``BATCH`` issues of the repository of the target."""
    results: dict[int, tuple[str, ...] | None] = {}
    numbers = list(dict.fromkeys(number for _, number in issues))  # two names can give one issue twice
    try:
        await read_closing(github, target.repository, target.repository_id, numbers, results, token=token)
    finally:  # also when the room ends: what was read counts
        for issue in issues:
            if issue[1] in results:
                if results[issue[1]] is None:
                    proofs.unproven[issue] = "unreadable"
                else:
                    proofs.closing[issue] = results[issue[1]]


async def _store(db: AsyncSession, issue: IssueKey, pull: int, outcome: PullOutcome) -> None:
    """Store a final outcome in a session of its own, so that a failure does not expire the caller's objects.

    Another session can store the first outcome at the same moment. This round then still has its own reading, and
    ``pull_facts`` compares the two. An outcome that was not stored is read again in the next round.
    """
    try:
        async with AsyncSession(db.bind, expire_on_commit=False) as own, own.begin():
            await store_pull_outcome(own, issue[0], issue[1], pull, outcome)
    except (SQLAlchemyError, AuditWriteError) as error:
        logger.info("The outcome of a pull request was not stored: %s", type(error).__name__)


async def _prove_one(  # noqa: PLR0913
    db: AsyncSession, github: _CountedClient, token: str | None, issue: IssueKey, blockers: list[Blocker],
    known: _Known, target: BaseTarget, proofs: ProofRound, batch: Callable[[IssueKey], list[IssueKey]], *, store: bool,
) -> None:
    """Ask what is missing for one issue: its pull requests, its repository, and then the comparison."""
    while reasons := _reasons(blockers, known, target):
        unread = _pulls_to_read(issue, known, reasons, proofs)
        for pull in unread:
            outcome = proofs.outcomes[issue[0], pull] = await read_pull_outcome(github, issue[0], pull, token=token)
            if outcome.state == "unreadable":
                proofs.unproven[issue] = "unreadable"
            elif store:
                await _store(db, issue, pull, outcome)
            if github.room.ended:
                return
        if not unread:
            if ("repository_unresolved" not in reasons or known.facts.delivery == "none"
                    or known.facts.repository_id is not None or target.repository_id is None):
                break
            number = await _read_number(github, issue[0], token)
            if number is None:
                proofs.unproven[issue] = "unreadable"
                return
            proofs.repository_ids[issue[0]] = number
        known = (await _look_up(db, blockers, target, proofs))[issue]
        await db.commit()
    if _asks_closing(blockers, known, target):
        if issue not in proofs.closing and issue not in proofs.unproven:
            await _read_batch(github, token, batch(issue), target, proofs)
        for merge_sha in proofs.closing.get(issue, ()):
            contained = await _is_contained(github, token, target, merge_sha)
            if contained is None:
                proofs.unproven[issue] = "unreadable"
            if contained:
                break
        return
    merge_sha = known.facts.merge_commit_sha
    if "merge_unproven" not in reasons or known.facts.delivery == "none" or merge_sha is None:
        return
    if await _is_contained(github, token, target, merge_sha) is None:
        proofs.unproven[issue] = "unreadable"


async def prove(  # noqa: PLR0913
    db: AsyncSession, client: GithubClient, scope: TeamGithubScope, blockers: Collection[Blocker], target: BaseTarget,
    *, room: RequestRoom, store: bool = True, turns: dict[int, IssueKey] | None = None,
) -> ProofRound:
    """Ask GitHub for what the rules do not know about these blockers. Give the result to ``load_facts``.

    ``db`` must have no pending writes: this commits. The blockers take turns. A blocker that the limit cuts off starts
    the next round, but not when it was the only one asked: then it needs more than a round, and others must come first.
    ``store=False`` writes nothing to the database. ``turns``: whose turn is next, for a caller that is not the poll.
    """
    turns = _NEXT if turns is None else turns
    proofs = ProofRound({}, {}, {}, {})
    github, scope_id = _CountedClient(client, room), scope.id
    links: dict[IssueKey, list[Blocker]] = defaultdict(list)
    for blocker in blockers:
        links[blocker.repository, blocker.number].append(blocker)
    found = await _look_up(db, blockers, target, proofs)
    await db.commit()
    turn = sorted(issue for issue, known in found.items() if _reasons(links[issue], known, target))
    try:
        token = await _read_token(scope)
    except (GithubAppAuthError, ValueError) as error:
        logger.info("No read credential for scope %s: %s", scope_id, type(error).__name__)
        proofs.unproven.update(dict.fromkeys(turn, "unreadable"))
        return proofs
    if room.ended:
        return proofs
    start = bisect_left(turn, turns[scope_id]) if scope_id in turns else 0
    turn = turn[start:] + turn[:start]

    def batch(first: IssueKey) -> list[IssueKey]:
        """The issue that has its turn, and those after it that need the same reading."""
        after = turn[turn.index(first) + 1:]
        # ``found`` is from before the round: it does not know yet that ``first`` needs the reading now.
        return [first, *(each for each in after if each not in proofs.closing and each not in proofs.unproven
                         and _asks_closing(links[each], found[each], target))][:BATCH]

    for issue, following in zip(turn, turn[1:] + turn[:1], strict=True):
        left = room.left
        try:
            await _prove_one(db, github, token, issue, links[issue], found[issue], target, proofs, batch, store=store)
        except RoundOver:
            pass
        too_large = room.ended == "limit" and not room.asked and room.left < left
        if too_large:
            proofs.unproven[issue] = "too_many_requests"
        if room.ended:
            # A blocker without an answer from the network had its turn. One that was refused or cut off did not.
            turns[scope_id] = following if too_large or room.ended == "network" else issue
            break
        room.asked |= room.left < left
    return proofs
