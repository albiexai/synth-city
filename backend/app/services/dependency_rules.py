"""Decide when a blocker is done, and what then holds a work item.

It is pure: the state of an issue comes from GitHub's links, the rest from the factory's own records, and the caller
has read both. What is not known holds with its own reason. It is never "no links" and never "done".
"""
from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Literal, get_args

from app.services.campaign_progress_service import IssueKey
from app.services.issue_links_service import Blocker, IssueLinks

# The order matters: the first reason that applies is the reason of the item.
HoldReason = Literal[
    "links_unread",  # the links of this item, or the issue of its mark, could not be read
    "blocker_unknown",  # fewer links than the count, or an unreadable blocker
    "repository_unresolved",  # the factory has records under a name that it cannot match to a repository
    "blocker_cancelled",  # closed as not planned or as a duplicate, also after a delivery
    "blocker_reopened",  # delivered by this factory, then opened again
    "merge_unproven",  # a pull request whose outcome, commit or comparison is not known, or that was not read
    "merge_not_in_base",  # delivered, but not in the code this item starts from
    "blocked",  # an undone blocker, by rule 2 or an open issue under rule 5
]
Rule = Literal["2", "2a", "3", "4", "5"]
# Why a merge or a repository is not known. ``None`` with an undone reason: not asked yet, or a record is missing.
Unproven = Literal[
    "unreadable",  # the factory could not read it on GitHub
    "too_many_requests",  # the check needs more requests than one round allows
]


@dataclass(frozen=True)
class BaseTarget:
    repository: str
    repository_id: int | None  # None: the repository is not resolved
    branch: str
    head_sha: str | None  # None: could not be read


@dataclass(frozen=True)
class BlockerFacts:
    """The factory's records of one blocker, already looked up under all names of its repository."""
    unfinished: bool  # a current work item of any team that is not finished
    delivery: Literal["none", "merged", "superseded"]  # from the newest record
    merge_commit_sha: str | None  # of that record; None: not known
    unresolved_pulls: frozenset[int]  # factory pull requests without a known outcome
    contained: bool | None  # is the merge commit in the head of the target; None: not known
    repository_unresolved: bool  # records with this number exist under an unresolved name
    link_unverified: bool = False  # each unresolved one is merged, but no exact record links it to the issue
    repository_id: int | None = None  # the current number, for a blocker that came without one
    unproven: Unproven | None = None
    # For an issue that this factory did not deliver: each merge commit that delivered it, the newest first, and whether
    # it is in the head of the target. None: not read. Empty: it was closed without a pull request.
    closing: tuple[tuple[str, bool | None], ...] | None = None


@dataclass(frozen=True)
class BlockerResult:
    blocker: Blocker
    from_mark: bool
    done: bool
    reason: HoldReason | None
    rule: Rule
    required_sha: str | None  # the merge that the prepared workspace must contain
    link_unverified: bool = False  # why the merge is not proven: no verified link from the issue to a pull request
    unproven: Unproven | None = None  # why it is not proven: what the last round could not read


@dataclass(frozen=True)
class Hold:
    reason: HoldReason
    blockers: tuple[BlockerResult, ...]  # the undone ones, each with its own reason; empty when only a reading failed


@dataclass(frozen=True)
class Evaluation:
    issue: IssueKey
    target: BaseTarget
    started: bool
    links: IssueLinks
    mark_event_id: int | None  # with no result ``from_mark``: the marked issue could not be read
    results: tuple[BlockerResult, ...]  # done and undone
    observed_at: datetime  # when the reading of the links and labels began

    @property
    def hold(self) -> Hold | None:
        """What keeps the item from starting. A link that came after the start does not stop a started item."""
        return self._undone(mark=True, links=not self.started)

    @property
    def warning(self) -> Hold | None:
        """What the links of a started item would hold. It stops nothing."""
        return self._undone(mark=False, links=True) if self.started else None

    @property
    def required_shas(self) -> tuple[str, ...]:
        """The merges that the workspace must contain, from the same blockers that can hold the item."""
        return tuple(dict.fromkeys(
            result.required_sha for result in self.results
            if result.required_sha is not None and (result.from_mark or not self.started)
        ))

    def same_decision(self, other: Evaluation) -> bool:
        """Compare everything that decides. Only the reading times and GitHub's count of the links may differ."""
        return self._decision() == other._decision()

    def _decision(self) -> tuple:
        return (self.issue, self.target, self.started, self.mark_event_id,
                self.links.status, self.links.complete, self.results)

    def _undone(self, *, mark: bool, links: bool) -> Hold | None:
        blockers = tuple(
            result for result in self.results if not result.done and (mark if result.from_mark else links))
        reasons = {result.reason for result in blockers}
        if mark and self.mark_event_id is not None and not any(result.from_mark for result in self.results):
            reasons.add("links_unread")
        if links and self.links.status != "read":
            reasons.add("links_unread")
        elif links and not self.links.complete:
            reasons.add("blocker_unknown")
        return Hold(min(reasons, key=get_args(HoldReason).index), blockers) if reasons else None


def _same_repository(blocker: Blocker, target: BaseTarget, known_number: int | None = None) -> bool | None:
    """Compare GitHub's numbers, or the names when a number is missing. ``None``: two names, perhaps one repository."""
    number = known_number if blocker.repository_id is None else blocker.repository_id
    if number is not None and target.repository_id is not None:
        return number == target.repository_id
    return True if blocker.repository == target.repository.lower() else None


def judge(blocker: Blocker, facts: BlockerFacts, target: BaseTarget) -> tuple[Rule, HoldReason | None, str | None]:
    """The first rule that applies, the reason when the blocker is not done, and the merge that the item needs."""
    closed_as = blocker.state_reason if blocker.state == "closed" else None
    if blocker.state == "open" and blocker.state_reason == "REOPENED" and facts.delivery != "none":
        return "2a", "blocker_reopened", None
    if facts.unfinished:
        return "2", "blocked", None
    if closed_as in ("NOT_PLANNED", "DUPLICATE"):
        return "5", "blocker_cancelled", None
    # A superseded end names one merged part. It does not say that the whole issue is done.
    if facts.delivery == "merged" or (facts.delivery == "superseded" and closed_as == "COMPLETED"):
        same_repository = _same_repository(blocker, target, facts.repository_id)
        if same_repository is None:
            return "3", "repository_unresolved", None
        if not same_repository:
            return "3", None, None
        sha = facts.merge_commit_sha
        if sha is None or target.head_sha is None or facts.contained is None:
            return "3", "merge_unproven", sha
        return "3", None if facts.contained else "merge_not_in_base", sha
    if facts.unresolved_pulls:
        return "3", "merge_unproven", None
    if facts.repository_unresolved:
        return "3", "repository_unresolved", None
    if closed_as == "COMPLETED":
        return _closed_by_others(blocker, facts, target)
    return "5", "blocked", None


def _closed_by_others(
    blocker: Blocker, facts: BlockerFacts, target: BaseTarget,
) -> tuple[Rule, HoldReason | None, str | None]:
    """Rule 4: completed, and not by this factory. A pull request that delivered it must be in the target (#3220).

    One merge in the target is enough: a backport to another branch must not hold the item for ever.
    """
    same_repository = _same_repository(blocker, target, facts.repository_id)
    if same_repository is False:
        return "4", None, None
    if same_repository is None:
        return "4", "repository_unresolved", None
    if facts.closing is None:
        return "4", "merge_unproven", None
    if not facts.closing:
        return "4", None, None
    if found := next((sha for sha, contained in facts.closing if contained), None):
        return "4", None, found
    unknown = any(contained is None for _, contained in facts.closing)
    return "4", "merge_unproven" if unknown else "merge_not_in_base", facts.closing[0][0]


def evaluate(
    issue: IssueKey, target: BaseTarget, links: IssueLinks, mark: Blocker | None,
    facts: Mapping[IssueKey, BlockerFacts], *, started: bool, observed_at: datetime, mark_event_id: int | None = None,
) -> Evaluation:
    """Judge every link and the mark. ``facts`` must have each of them: a missing one raises.

    A ``mark_event_id`` without a ``mark`` says that the marked issue could not be read.
    """
    results = []
    for blocker, from_mark in (*((link, False) for link in links.blockers), *(((mark, True),) if mark else ())):
        known = facts[blocker.repository, blocker.number]
        rule, reason, sha = judge(blocker, known, target)
        results.append(BlockerResult(blocker, from_mark, reason is None, reason, rule, sha,
                                     reason == "merge_unproven" and known.link_unverified,
                                     known.unproven if reason in ("merge_unproven", "repository_unresolved") else None))
    return Evaluation(issue, target, started, links, mark_event_id, tuple(results), observed_at)


def find_cycles(edges: Mapping[IssueKey, Collection[IssueKey]]) -> list[tuple[IssueKey, ...]]:
    """The groups of issues that wait for each other, and each issue that blocks itself. ``edges``: issue to blockers.

    Tarjan's strongly connected components with a path of its own: a long line of issues must not end the recursion.
    """
    order: dict[IssueKey, int] = {}
    lowest: dict[IssueKey, int] = {}  # the first issue that this one can reach, by its place in the order
    ungrouped: list[IssueKey] = []
    path, cycles = [], []
    for start in edges:
        following = None if start in order else start
        while following or path:
            if following:
                order[following] = lowest[following] = len(order)
                ungrouped.append(following)
                path.append((following, iter(edges.get(following, ()))))
            issue, blockers = path[-1]
            following = None
            for blocker in blockers:
                if blocker not in order:
                    following = blocker
                    break
                if blocker in lowest:
                    lowest[issue] = min(lowest[issue], order[blocker])
            if following:
                continue
            path.pop()
            reached = lowest[issue]
            if path:
                lowest[path[-1][0]] = min(lowest[path[-1][0]], reached)
            if reached == order[issue]:
                place = ungrouped.index(issue)
                group, ungrouped[place:] = ungrouped[place:], []
                for each in group:
                    del lowest[each]  # a later issue that reaches this group is no part of it
                if len(group) > 1 or issue in edges.get(issue, ()):
                    cycles.append(tuple(sorted(group)))
    return sorted(cycles)


def to_json(evaluation: Evaluation) -> dict:
    return json.loads(json.dumps(asdict(evaluation), default=datetime.isoformat))


def from_json(value: dict) -> Evaluation:
    """Read what ``to_json`` wrote. Other keys beside the evaluation are left out; a missing field raises."""
    links = value["links"]
    return Evaluation(
        issue=tuple(value["issue"]),
        target=BaseTarget(**value["target"]),
        started=value["started"],
        links=IssueLinks(**{
            **links,
            "issue": tuple(links["issue"]),
            "blockers": tuple(Blocker(**blocker) for blocker in links["blockers"]),
            "read_at": links["read_at"] and datetime.fromisoformat(links["read_at"]),
        }),
        mark_event_id=value["mark_event_id"],
        results=tuple(
            BlockerResult(**{**result, "blocker": Blocker(**result["blocker"])}) for result in value["results"]),
        observed_at=datetime.fromisoformat(value["observed_at"]),
    )
