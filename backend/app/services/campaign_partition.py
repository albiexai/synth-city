"""DP-C3a: each issue of a campaign in one group. Pure: the caller reads the issues, work rows and deliveries."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

from app.services.campaign_progress_service import IssueKey, classify_progress
from app.services.work_item_states import disposition_kind

Group = Literal["done", "under_way", "attention", "held_or_queued", "not_started"]
# Every other status needs attention: escalated, failed and an unknown one, so that the sum stays complete.
_GROUPS: dict[str, Group] = {
    "pending": "held_or_queued", "cancelled": "not_started",
    **dict.fromkeys(("dispatched", "verifying", "ready_for_review", "awaiting_human_review"), "under_way"),
}
# Two current rows of one issue (two scopes can spell one repository differently): the first of these wins.
_PRECEDENCE: tuple[Group, ...] = ("attention", "under_way", "held_or_queued")


@dataclass(frozen=True)
class CampaignPartition:
    groups: Mapping[IssueKey, Group]  # each issue once
    closed_without_delivery: frozenset[IssueKey]
    uncertain: frozenset[IssueKey]  # beside the total, never in it
    elsewhere: frozenset[IssueKey]  # with another factory (#2901): beside the total, and in no other count

    @property
    def total(self) -> int:
        return len(self.groups)


def _group(row) -> Group:
    if disposition_kind(row.dispatch_status, row.attention_disposition):
        return "held_or_queued"
    return _GROUPS.get(row.dispatch_status, "attention")


def partition(issues: Mapping[IssueKey, object], rows: Iterable[tuple[IssueKey, object]],
              delivered: Collection[IssueKey], *, unplaced_delivery: bool,
              elsewhere: Collection[IssueKey] = ()) -> CampaignPartition:
    """Group the campaign's issues. ``issues`` have ``state`` and ``state_reason``; ``rows`` are work rows by issue.

    ``elsewhere`` are the issues that another factory has. A delivery of this factory keeps its issue here.
    """
    theirs = frozenset(key for key in elsewhere if key in issues and key not in delivered)
    issues = {key: issue for key, issue in issues.items() if key not in theirs}
    counts = classify_progress(
        {key: issue.state for key, issue in issues.items()}, delivered,
        state_reasons={key: issue.state_reason for key, issue in issues.items()},
        unplaced_delivery=unplaced_delivery)
    current: defaultdict[IssueKey, set[Group]] = defaultdict(set)
    for key, row in rows:
        if row.milestone_replaced_at is None:
            current[key].add(_group(row))
    groups: dict[IssueKey, Group] = dict.fromkeys(counts.done, "done")
    for key in counts.remaining:
        groups[key] = next((group for group in _PRECEDENCE if group in current.get(key, ())), "not_started")
    return CampaignPartition(groups, frozenset(counts.closed_without_delivery), frozenset(counts.uncertain),
                             theirs)
