"""#1245 split 1: the "where the time went" stage engine (design §3).

A pure function, with no database: one attempt's window and its typed intervals become per-stage and per-group
seconds that reconcile with the attempt's time. The collectors that build the intervals are #1417 and #1418, and the
snapshot section that shows them is #1419.

The rules are the Supervisor's design answers (2026-11-27):
- At each instant the highest group present takes the time: waiting on someone, then process, then active.
  Concurrent stages in that group share the instant equally, so the shares add up to the group's time.
- Active time comes only from recorded intervals. Time no interval covers is unaccounted, never active.
- Each stage's own wall time and the overlap (time covered more than once) are reported beside the shares.
- #1564: the uncovered spans themselves are returned too, so the snapshot can say why each part is unaccounted.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from fractions import Fraction
from itertools import pairwise

GROUPS = ("waiting", "process", "active")  # precedence, highest first


@dataclass(frozen=True)
class AttemptWindow:
    start: datetime
    end: datetime  # the merge delivery, or ``as_of`` while the attempt is open
    start_label: str | None = None  # e.g. "from campaign membership; ready time not recorded"


@dataclass(frozen=True)
class WaitFacts:
    """#1496: a decision wait's request kind and outcome as recorded, and its correction class: ``small`` (a
    correction batch adding 2 or fewer paths), ``other``, or ``unknown`` when its kind or path baseline isn't
    recorded."""
    request_kind: str | None
    outcome: str | None
    correction: str


@dataclass(frozen=True)
class StageInterval:
    group: str
    stage: str  # e.g. "decision", "required_check", "review", "planning"
    actor: str  # who had to act: a role, a check name or a verifier
    start: datetime
    end: datetime
    wait: WaitFacts | None = None  # a decision wait's facts (#1496)


@dataclass
class StageShare:
    group: str
    stage: str
    actor: str
    share_seconds: float = 0.0  # this stage's part of the attempt's time
    wall_seconds: float = 0.0  # its own time in the window, whatever else ran
    share_exact: Fraction = Fraction(0)  # the same part from recorded microseconds, exactly (#1495)
    class_exact: dict[str, Fraction] = field(default_factory=dict)  # that part by wait correction class (#1496)


@dataclass
class AttemptStages:
    total_seconds: float
    start_label: str | None
    groups: dict[str, float] = field(default_factory=dict)
    stages: list[StageShare] = field(default_factory=list)
    unaccounted_seconds: float = 0.0
    overlap_seconds: float = 0.0  # time covered by more than one stage
    total_exact: Fraction = Fraction(0)  # the window from recorded microseconds, exactly (#1495)
    groups_exact: dict[str, Fraction] = field(default_factory=dict)  # each group's time, exactly (#1496)
    gaps: list[tuple[datetime, datetime]] = field(default_factory=list)  # the unaccounted spans (#1564)


def breakdown(window: AttemptWindow, intervals: list[StageInterval]) -> AttemptStages:
    """Split the window over its intervals. The groups plus the unaccounted time equal the window."""
    if window.end < window.start:
        raise ValueError("an attempt window ends before it starts")
    clipped: list[tuple[datetime, datetime, tuple[str, str, str], WaitFacts | None]] = []
    for interval in intervals:
        if interval.group not in GROUPS:
            raise ValueError(f"unknown stage group: {interval.group}")
        if interval.end < interval.start:
            raise ValueError("a stage interval ends before it starts")
        start, end = max(interval.start, window.start), min(interval.end, window.end)
        if start < end:
            clipped.append((start, end, (interval.group, interval.stage, interval.actor), interval.wait))
    keys = sorted({key for _, _, key, _ in clipped}, key=lambda key: (GROUPS.index(key[0]), key[1], key[2]))
    shares = {key: StageShare(*key) for key in keys}
    groups = dict.fromkeys(GROUPS, 0.0)
    groups_exact = dict.fromkeys(GROUPS, Fraction(0))
    unaccounted = overlap = 0.0
    gaps: list[tuple[datetime, datetime]] = []
    edges = sorted({window.start, window.end, *(t for start, end, _, _ in clipped for t in (start, end))})
    for left, right in pairwise(edges):
        seconds = (right - left).total_seconds()
        covering = [(key, wait) for start, end, key, wait in clipped if start <= left and right <= end]
        present = {key for key, _ in covering}  # one stage counts once
        for key in present:
            shares[key].wall_seconds += seconds
        if not present:
            unaccounted += seconds
            gaps.append((left, right))  # never adjacent: every edge bounds an interval of positive length
            continue
        if len(present) > 1:
            overlap += seconds
        top = min(GROUPS.index(key[0]) for key in present)
        sharing = [key for key in present if GROUPS.index(key[0]) == top]
        groups[GROUPS[top]] += seconds
        groups_exact[GROUPS[top]] += exact_seconds(right - left)
        for key in sharing:
            part = exact_seconds(right - left) / len(sharing)
            shares[key].share_seconds += seconds / len(sharing)
            shares[key].share_exact += part
            waits = [wait for covered, wait in covering if covered == key]  # its intervals share its part equally
            for wait in waits:
                if wait is not None:
                    classes = shares[key].class_exact
                    classes[wait.correction] = classes.get(wait.correction, Fraction(0)) + part / len(waits)
    return AttemptStages(
        total_seconds=(window.end - window.start).total_seconds(), start_label=window.start_label, groups=groups,
        stages=[shares[key] for key in keys], unaccounted_seconds=unaccounted,
        overlap_seconds=overlap, total_exact=exact_seconds(window.end - window.start), groups_exact=groups_exact,
        gaps=gaps)


def exact_seconds(duration: timedelta) -> Fraction:
    """A recorded duration in seconds, exactly: timestamps keep whole microseconds (#1495)."""
    return Fraction(duration // timedelta(microseconds=1), 1_000_000)
