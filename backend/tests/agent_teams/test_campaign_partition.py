"""DP-C3a: each issue of a campaign is in one group, so the groups add up to the total."""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from app.services.campaign_partition import partition
from app.services.github_dispatch_service import DISPATCH_STATUSES

REPLACED_AT = datetime(2026, 11, 20)
OPEN = SimpleNamespace(state="open", state_reason=None)


def _row(status, mark=None, replaced=None):
    return SimpleNamespace(dispatch_status=status, attention_disposition={"kind": mark} if mark else None,
                           milestone_replaced_at=replaced)


def _groups(*rows):
    key = ("o/a", 1)
    return partition({key: OPEN}, [(key, row) for row in rows], (), unplaced_delivery=False).groups[key]


def test_groups_sum_to_the_total():
    groups = {"pending": "held_or_queued", "dispatched": "under_way", "verifying": "under_way",
              "ready_for_review": "under_way", "awaiting_human_review": "under_way", "escalated": "attention",
              "failed": "attention", "cancelled": "not_started",
              # A row that says done, or a status this code does not know, without a delivery: someone must look.
              "merged": "attention", "completed": "attention", "a_later_status": "attention"}
    assert set(groups) == DISPATCH_STATUSES | {"a_later_status"}
    cases = [(status, mark) for status in groups for mark in (None, "split", "waiting")]
    issues = {("o/a", n): OPEN for n in range(len(cases))}
    rows = [(("o/a", n), _row(status, mark)) for n, (status, mark) in enumerate(cases)]
    held = {("escalated", "split"), ("escalated", "waiting"), ("pending", "waiting")}
    expected = {("o/a", n): "held_or_queued" if case in held else groups[case[0]] for n, case in enumerate(cases)}
    issues |= {("o/a", 100): OPEN, ("o/a", 101): OPEN,
               ("o/a", 102): SimpleNamespace(state="closed", state_reason="not_planned"),
               ("o/a", 103): SimpleNamespace(state="closed", state_reason=None)}
    expected |= {("o/a", 100): "not_started", ("o/a", 101): "done"}

    result = partition(issues, rows, {("o/a", 101)}, unplaced_delivery=True)

    assert result.groups == expected
    assert result.total == len(cases) + 2
    assert (result.closed_without_delivery, result.uncertain) == ({("o/a", 102)}, {("o/a", 103)})


def test_replaced_escalated_row_is_not_attention():
    assert _groups(_row("escalated", replaced=REPLACED_AT)) == "not_started"


@pytest.mark.parametrize("first, second, group", [
    (_row("escalated", replaced=REPLACED_AT), _row("pending"), "held_or_queued"),
    # Two current rows: two scopes of one team can spell one repository differently.
    (_row("cancelled"), _row("pending"), "held_or_queued"),
    (_row("dispatched"), _row("escalated"), "attention"),
])
def test_replaced_row_does_not_hide_the_current_one(first, second, group):
    assert _groups(first, second) == _groups(second, first) == group
