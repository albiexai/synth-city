"""Compute the chain view of one campaign: columns, lanes, outside blockers and the longest remaining chain.

It is pure: the caller has read the issues, their links and their decisions. It is for display only. It decides no
dispatch, and it does not project for a reader.
"""
from __future__ import annotations

from collections import Counter, deque
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, get_args

from app.services.campaign_progress_service import IssueKey
from app.services.dependency_rules import Evaluation, HoldReason
from app.services.issue_links_service import Blocker, IssueLinks

# The order matters: the shown state is the last one of this list that applies.
ChainState = Literal[
    "with_another_factory", "delivered", "under_way", "ready", "blocked", "label_missing", "needs_attention"]
ProblemReason = Literal["cycle", "links_unread", "blocker_unknown", "blocker_cancelled"]
OTHER_LANE = "Other"


@dataclass(frozen=True)
class ChainIssue:
    key: IssueKey
    title: str
    labels: tuple[str, ...]
    states: frozenset[ChainState]
    done: bool
    delivery_note: Literal["closed_without_delivery"] | None  # an explanation, not a seventh state
    owner: str | None
    work_item_id: int | None
    links: IssueLinks
    evaluation: Evaluation | None


@dataclass(frozen=True)
class Station:
    issue: ChainIssue
    state: ChainState
    column: int
    lane: str
    row: int
    waits_for: tuple[int, ...]  # campaign issues that hold this one
    outside: tuple[IssueKey, ...]  # outside blockers that hold this one


@dataclass(frozen=True)
class Link:
    from_number: int  # the blocker
    to_number: int
    longest: bool


@dataclass(frozen=True)
class Outside:
    blocker: Blocker
    reason: HoldReason
    holds: tuple[int, ...]


@dataclass(frozen=True)
class Problem:
    reason: ProblemReason
    numbers: tuple[int, ...]  # for a cycle, its members
    behind: tuple[int, ...] = ()  # not placed, because a cycle is in front of them
    blocker: Blocker | None = None


@dataclass(frozen=True)
class Longest:
    numbers: tuple[int, ...]
    length: int  # the issues on the path that are not done
    incomplete: bool


@dataclass(frozen=True)
class Chain:
    lanes: tuple[str, ...]
    stations: tuple[Station, ...]
    links: tuple[Link, ...]
    outside: tuple[Outside, ...]
    problems: tuple[Problem, ...]
    longest: Longest


Graph = dict[IssueKey, set[IssueKey]]
Judged = dict[IssueKey, tuple[Blocker, HoldReason | None]]


def _judged(issue: ChainIssue, campaign: dict[IssueKey, ChainIssue]) -> Judged:
    """Each blocker of an issue, with the reason why it is not done, or ``None``. The evaluation decides when it can."""
    results = issue.evaluation.results if issue.evaluation else ()
    judged: Judged = {}
    for result in results:
        key = (result.blocker.repository, result.blocker.number)
        if judged.get(key, (None, None))[1] is None:  # a link and the mark: one undone result holds
            judged[key] = result.blocker, result.reason
    for blocker in issue.links.blockers:
        key = (blocker.repository, blocker.number)
        if key in judged:
            continue
        closed_as = blocker.state_reason if blocker.state == "closed" else None
        inside = campaign.get(key)
        if closed_as in ("NOT_PLANNED", "DUPLICATE"):
            reason = "blocker_cancelled"
        elif inside and inside.done and blocker.state == "open" and blocker.state_reason == "REOPENED":  # rule 2a
            reason = "blocker_reopened"
        elif inside.done if inside else closed_as == "COMPLETED":
            reason = None
        else:
            reason = "blocked"
        judged[key] = blocker, reason
    return judged


def _order(nodes: Graph, before: Graph) -> list[IssueKey]:
    """Topological order. A node in a cycle, or behind one, is not in the result."""
    waiting = Counter({node: len(before[node]) for node in nodes})
    free = deque(node for node in nodes if not waiting[node])
    order = []
    while free:
        order.append(free.popleft())
        for node in nodes[order[-1]]:
            waiting[node] -= 1
            if not waiting[node]:
                free.append(node)
    return order


def _cycles(rest: set[IssueKey], after: Graph, before: Graph) -> list[Problem]:
    """Kosaraju without recursion. Each issue behind several cycles is listed with the first one only."""
    finished, seen = [], set()
    for start in rest:
        if start in seen:
            continue
        seen.add(start)
        stack = [(start, iter(after[start]))]
        while stack:
            node, nodes = stack[-1]
            found = next((item for item in nodes if item not in seen), None)
            if found is None:
                stack.pop()
                finished.append(node)
            else:
                seen.add(found)
                stack.append((found, iter(after[found])))
    cycles, seen = [], set()
    for start in reversed(finished):
        if start in seen:
            continue
        group, todo = [start], [start]
        seen.add(start)
        while todo:
            for node in before[todo.pop()]:
                if node in rest and node not in seen:
                    seen.add(node)
                    group.append(node)
                    todo.append(node)
        if len(group) > 1 or start in after[start]:
            cycles.append(sorted(group))
    taken = {node for group in cycles for node in group}
    problems = []
    for group in sorted(cycles):
        behind, todo = [], list(group)
        while todo:
            for node in after[todo.pop()]:
                if node not in taken:
                    taken.add(node)
                    behind.append(node)
                    todo.append(node)
        problems.append(Problem("cycle", tuple(n for _, n in group), tuple(sorted(n for _, n in behind))))
    return problems


def _longest(order: list[IssueKey], after: Graph, campaign: dict[IssueKey, ChainIssue]) -> tuple[int, tuple]:
    """The path with the most undone issues, then the lowest numbers. Done issues at its ends are cut."""
    best: dict[IssueKey, tuple[int, tuple]] = {}  # minus the count, and the path from this node
    for node in reversed(order):
        count, path = min((best[item] for item in after[node] if item in best and best[item][0]), default=(0, ()))
        best[node] = count - (not campaign[node].done), (node, *path)
    return min((best[node] for node in order if not campaign[node].done), default=(0, ()))


def build_chain(issues: Sequence[ChainIssue], lanes: Sequence[str]) -> Chain:
    campaign = {issue.key: issue for issue in sorted(issues, key=lambda issue: issue.key)}
    judged = {key: _judged(issue, campaign) for key, issue in campaign.items()}
    after: Graph = {key: set() for key in campaign}
    before: Graph = {key: set() for key in campaign}
    for key, blockers in judged.items():
        for blocker in blockers.keys() & campaign.keys():
            after[blocker].add(key)
            before[key].add(blocker)
    order = _order(after, before)
    columns: dict[IssueKey, int] = {}
    for key in order:
        columns[key] = max((columns[item] + 1 for item in before[key]), default=0)

    names = list(dict.fromkeys(lanes)) or [OTHER_LANE]  # without lane labels there is one lane
    lane_of = {key: next((name for name in names if name in campaign[key].labels), OTHER_LANE) for key in columns}
    if OTHER_LANE in lane_of.values() and OTHER_LANE not in names:
        names.append(OTHER_LANE)
    rows: Counter = Counter()
    stations = []
    held: dict[IssueKey, list[tuple[HoldReason, Blocker, int]]] = {}
    cancelled: dict[IssueKey, list[tuple[Blocker, int]]] = {}
    for key, issue in campaign.items():
        undone = {} if issue.done else {item: value for item, value in judged[key].items() if value[1]}
        for item, (blocker, reason) in undone.items():
            if reason == "blocker_cancelled":
                cancelled.setdefault(item, []).append((blocker, key[1]))
            if item not in campaign:
                held.setdefault(item, []).append((reason, blocker, key[1]))
        if key not in columns:
            continue
        cell = columns[key], lane_of[key]
        stations.append(Station(
            issue, max(issue.states, key=get_args(ChainState).index), *cell, rows[cell],
            tuple(sorted(item[1] for item in undone if item in campaign)),
            tuple(sorted(item for item in undone if item not in campaign))))
        rows[cell] += 1

    unread = tuple(
        key[1] for key, issue in campaign.items()
        if issue.links.status != "read" or (
            issue.evaluation and issue.evaluation.mark_event_id is not None
            and not any(result.from_mark for result in issue.evaluation.results)))
    incomplete = tuple(
        key[1] for key, issue in campaign.items() if issue.links.status == "read" and not issue.links.complete)
    problems = _cycles(campaign.keys() - columns.keys(), after, before)
    problems += [Problem(reason, numbers) for reason, numbers in
                 (("links_unread", unread), ("blocker_unknown", incomplete)) if numbers]
    problems += [
        Problem("blocker_cancelled", tuple(number for _, number in found), blocker=found[0][0])
        for _, found in sorted(cancelled.items())]

    count, path = _longest(order, after, campaign)
    steps = set(zip(path, path[1:]))
    # An unknown link of a remaining issue can hide a longer chain (#3700). A done issue does not count here.
    remaining = {key[1] for key, issue in campaign.items() if not issue.done}
    longer = len(columns) < len(campaign) or not remaining.isdisjoint(unread + incomplete)
    return Chain(
        lanes=tuple(names),
        stations=tuple(sorted(stations, key=lambda item: (item.column, names.index(item.lane), item.row))),
        links=tuple(
            Link(source[1], target[1], (source, target) in steps)
            for source in columns for target in sorted(after[source]) if target in columns),
        outside=tuple(
            Outside(found[0][1], min((reason for reason, _, _ in found), key=get_args(HoldReason).index),
                    tuple(number for _, _, number in found))
            for _, found in sorted(held.items())),
        problems=tuple(problems),
        longest=Longest(tuple(number for _, number in path), -count, longer))
