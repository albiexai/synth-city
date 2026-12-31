"""DP-C3a: each issue of a campaign is in one group, so the groups add up to the total."""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from app.services.campaign_partition import partition
from app.services.github_dispatch_service import DISPATCH_STATUSES
from app.services.other_factory_label_service import of_another_factory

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


def _scope(*other, dispatch="own-ready", design="own-design"):
    return SimpleNamespace(dispatch_label=dispatch, design_label=design, other_ready_labels=list(other))


@pytest.mark.parametrize("scopes, labels, theirs", [
    ([_scope("Their-Ready")], ("their-ready", "bug"), True),
    ([_scope("their-ready")], ("their-ready", "OWN-ready"), False),
    ([_scope("their-ready")], ("their-ready", "own-design"), False),
    ([_scope("their-ready")], ("bug",), False),
    ([_scope("their-ready")], (), False),  # no label, or labels that could not be read
    ([_scope()], ("their-ready",), False),
    # Two scopes of one repository disagree: any own label wins.
    ([_scope("their-ready"), _scope(dispatch="their-ready")], ("their-ready",), False),
])
def test_only_clear_labels_give_an_issue_to_another_factory(scopes, labels, theirs):
    assert of_another_factory(scopes, labels) is theirs


def test_another_factorys_issues_stand_beside_the_groups():
    closed = SimpleNamespace(state="closed", state_reason="completed")
    dropped = SimpleNamespace(state="closed", state_reason="not_planned")
    issues = {("o/a", 1): OPEN, ("o/a", 2): closed, ("o/a", 3): dropped, ("o/a", 4): closed, ("o/a", 5): OPEN}

    result = partition(issues, [], {("o/a", 4)}, unplaced_delivery=True,
                       elsewhere={("o/a", 1), ("o/a", 2), ("o/a", 3), ("o/a", 4)})

    # A delivery of this factory stays here, whatever the labels say now.
    assert result.elsewhere == {("o/a", 1), ("o/a", 2), ("o/a", 3)}
    assert result.groups == {("o/a", 4): "done", ("o/a", 5): "not_started"} and result.total == 2
    assert (result.closed_without_delivery, result.uncertain) == (set(), set())
