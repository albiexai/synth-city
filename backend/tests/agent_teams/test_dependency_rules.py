"""When a blocker is done, and what then holds a work item."""
import json
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from app.services.dependency_rules import (
    BaseTarget, BlockerFacts, Evaluation, Hold, evaluate, from_json, to_json,
)
from app.services.issue_links_service import Blocker, IssueLinks

pytestmark = pytest.mark.invariant

NOW = datetime(2026, 12, 24, 4, 30, 0, 123456)
ISSUE = ("o/r", 1)
MERGE, HEAD = "a" * 40, "b" * 40
TARGET = BaseTarget("o/r", 7, "release/v4.7", HEAD)
# No record of the factory, and GitHub says that no pull request closed the issue.
NO_RECORDS = BlockerFacts(False, "none", None, frozenset(), None, False, closing=())

OPEN, REOPENED, COMPLETED = ("open", None), ("open", "REOPENED"), ("closed", "COMPLETED")
NOT_PLANNED, DUPLICATE = ("closed", "NOT_PLANNED"), ("closed", "DUPLICATE")

UNFINISHED = {"unfinished": True}
MERGED = {"delivery": "merged", "merge_commit_sha": MERGE, "contained": True}
ELSEWHERE = {**MERGED, "contained": False}  # merged, but not into the branch of the target
SUPERSEDED = {**MERGED, "delivery": "superseded"}
UNREAD_PULL = {"unresolved_pulls": frozenset({9})}
UNRESOLVED = {"repository_unresolved": True}


def issue(state, number=5, repository="o/r", repository_id=7):
    return Blocker(repository, repository_id, number, f"issue {number}", *state)


def links(*blockers, **changes):
    value = IssueLinks(ISSUE, "read", True, len(blockers), blockers, NOW - timedelta(seconds=1))
    return replace(value, **changes)


def judge(*blockers, facts=None, mark=None, mark_event_id=None, started=False, target=TARGET, **link_changes):
    """Evaluate item o/r#1. ``facts`` has the records by issue number; without them there are none."""
    known = {(value.repository, value.number): NO_RECORDS for value in (*blockers, *([mark] if mark else []))}
    for key in known:
        known[key] = replace(NO_RECORDS, **(facts or {}).get(key[1], {}))
    return evaluate(ISSUE, target, links(*blockers, **link_changes), mark, known,
                    mark_event_id=mark_event_id, started=started, observed_at=NOW)


def decide(state, *records, target=TARGET, **where):
    """The rule and the reason for one blocker. The reason is ``None`` when it is done."""
    evaluation = judge(issue(state, **where), facts={5: {k: v for record in records for k, v in record.items()}},
                       target=target)
    result, = evaluation.results
    assert result.done is (result.reason is None)
    assert evaluation.hold == (None if result.done else Hold(result.reason, (result,)))
    return result.rule, result.reason


@pytest.mark.parametrize("state, records, expected", [
    pytest.param(REOPENED, [MERGED], ("2a", "blocker_reopened"), id="reopened"),
    pytest.param(OPEN, [UNFINISHED], ("2", "blocked"), id="unfinished"),
    pytest.param(NOT_PLANNED, [], ("5", "blocker_cancelled"), id="not-planned"),
    pytest.param(DUPLICATE, [], ("5", "blocker_cancelled"), id="duplicate"),
    pytest.param(COMPLETED, [MERGED], ("3", None), id="merge-in-base"),
    pytest.param(COMPLETED, [ELSEWHERE], ("3", "merge_not_in_base"), id="merge-not-in-base"),
    pytest.param(OPEN, [UNREAD_PULL], ("3", "merge_unproven"), id="unresolved-pull"),
    pytest.param(COMPLETED, [UNRESOLVED], ("3", "repository_unresolved"), id="unresolved-name"),
    pytest.param(COMPLETED, [], ("4", None), id="completed"),
    pytest.param(COMPLETED, [{"closing": None}], ("4", "merge_unproven"), id="closing-not-read"),
    pytest.param(COMPLETED, [{"closing": ((MERGE, None),)}], ("4", "merge_unproven"), id="closing-not-compared"),
    pytest.param(COMPLETED, [{"closing": ((MERGE, False),)}], ("4", "merge_not_in_base"), id="closing-elsewhere"),
    pytest.param(COMPLETED, [{"closing": ((HEAD, False), (MERGE, True))}], ("4", None), id="one-closing-in-base"),
    pytest.param(OPEN, [], ("5", "blocked"), id="open"),
    pytest.param(REOPENED, [], ("5", "blocked"), id="reopened-without-a-delivery"),
    pytest.param(("closed", None), [], ("5", "blocked"), id="closed-without-a-reason"),
    pytest.param(("closed", "SOMETHING_NEW"), [], ("5", "blocked"), id="closed-with-another-reason"),
])
def test_each_rule(state, records, expected):
    assert decide(state, *records) == expected


@pytest.mark.parametrize("state, records, expected", [
    pytest.param(REOPENED, [ELSEWHERE], ("2a", "blocker_reopened"), id="2a-before-merge"),
    pytest.param(REOPENED, [MERGED, UNREAD_PULL], ("2a", "blocker_reopened"), id="2a-before-pull"),
    pytest.param(REOPENED, [MERGED, UNRESOLVED], ("2a", "blocker_reopened"), id="2a-before-name"),
    pytest.param(NOT_PLANNED, [UNFINISHED], ("2", "blocked"), id="unfinished-before-cancelled"),
    pytest.param(COMPLETED, [UNFINISHED, MERGED], ("2", "blocked"), id="unfinished-before-merge"),
    pytest.param(OPEN, [UNFINISHED, UNREAD_PULL], ("2", "blocked"), id="unfinished-before-pull"),
    pytest.param(OPEN, [UNFINISHED, UNRESOLVED], ("2", "blocked"), id="unfinished-before-name"),
    pytest.param(COMPLETED, [UNFINISHED], ("2", "blocked"), id="unfinished-before-completed"),
    pytest.param(NOT_PLANNED, [MERGED], ("5", "blocker_cancelled"), id="cancelled-before-merge"),
    pytest.param(NOT_PLANNED, [UNREAD_PULL], ("5", "blocker_cancelled"), id="cancelled-before-pull"),
    pytest.param(NOT_PLANNED, [UNRESOLVED], ("5", "blocker_cancelled"), id="cancelled-before-name"),
    pytest.param(COMPLETED, [MERGED, UNREAD_PULL], ("3", None), id="merge-before-pull"),
    pytest.param(COMPLETED, [MERGED, UNRESOLVED], ("3", None), id="merge-before-name"),
    pytest.param(COMPLETED, [UNREAD_PULL, UNRESOLVED], ("3", "merge_unproven"), id="pull-before-name"),
])
def test_rule_order(state, records, expected):
    assert decide(state, *records) == expected


def test_reopened_with_its_merge_in_the_branch_holds():
    assert decide(REOPENED, MERGED) == ("2a", "blocker_reopened")
    assert decide(REOPENED, SUPERSEDED) == ("2a", "blocker_reopened")


def test_issue_left_open_after_its_merge_is_done():
    assert decide(OPEN, MERGED) == ("3", None)


def test_reopened_then_closed_as_completed_is_done_again():
    assert decide(COMPLETED, MERGED) == ("3", None)


def test_delivered_then_closed_as_duplicate_holds():
    assert decide(DUPLICATE, MERGED) == ("5", "blocker_cancelled")


def test_reopened_and_unfinished_says_reopened():
    assert decide(REOPENED, UNFINISHED, MERGED) == ("2a", "blocker_reopened")


def test_merged_into_another_branch_and_closed_as_completed_holds():
    assert decide(COMPLETED, ELSEWHERE) == ("3", "merge_not_in_base")


def test_unresolved_factory_pull_holds_a_closed_issue():
    assert decide(COMPLETED, UNREAD_PULL) == ("3", "merge_unproven")


def test_closed_issue_without_a_factory_pull_is_done():
    assert decide(COMPLETED) == ("4", None)


def test_superseded_original_that_is_open_is_not_done():
    assert decide(OPEN, SUPERSEDED) == ("5", "blocked")
    assert decide(("closed", None), SUPERSEDED) == ("5", "blocked")


def test_superseded_and_closed_needs_its_merge_in_the_branch():
    assert decide(COMPLETED, SUPERSEDED) == ("3", None)
    assert decide(COMPLETED, SUPERSEDED, {"contained": False}) == ("3", "merge_not_in_base")


@pytest.mark.parametrize("record, target", [
    pytest.param({"contained": None}, TARGET, id="not-compared"),
    pytest.param({"merge_commit_sha": None}, TARGET, id="no-commit"),
    pytest.param({}, replace(TARGET, head_sha=None), id="no-head"),
])
def test_merge_counts_only_with_its_whole_proof(record, target):
    assert decide(COMPLETED, MERGED, record, target=target) == ("3", "merge_unproven")


@pytest.mark.parametrize("repository, blocker_id, target_id, expected", [
    pytest.param("x/y", 8, 7, None, id="other-repository"),
    pytest.param("o/r", 8, 7, None, id="name-of-another-repository"),
    pytest.param("old/name", 7, 7, "merge_not_in_base", id="renamed"),
    pytest.param("o/r", None, None, "merge_not_in_base", id="same-name-without-a-number"),
    pytest.param("x/y", 8, None, "repository_unresolved", id="waiting-repository-unresolved"),
    pytest.param("x/y", None, 7, "repository_unresolved", id="blocker-repository-unresolved"),
])
def test_only_another_repository_is_done_by_its_merge_alone(repository, blocker_id, target_id, expected):
    where = {"repository": repository, "repository_id": blocker_id}
    assert decide(COMPLETED, ELSEWHERE, target=replace(TARGET, repository_id=target_id), **where) == ("3", expected)


def test_blocker_without_facts_is_an_error():
    with pytest.raises(KeyError):
        evaluate(ISSUE, TARGET, links(issue(COMPLETED)), None, {}, started=False, observed_at=NOW)


def test_first_reason_of_the_list_is_the_reason_of_the_item():
    """The blockers come in the reverse order of importance. Each step removes the most important one."""
    blockers = [issue(OPEN, 11), issue(COMPLETED, 12), issue(OPEN, 13), issue(REOPENED, 14), issue(DUPLICATE, 15),
                issue(COMPLETED, 16)]
    facts = {12: ELSEWHERE, 13: UNREAD_PULL, 14: MERGED, 16: UNRESOLVED}
    order = ["blocked", "merge_not_in_base", "merge_unproven", "blocker_reopened", "blocker_cancelled",
             "repository_unresolved"]
    assert judge(*blockers, facts=facts, status="unread", complete=False).hold.reason == "links_unread"
    assert judge(*blockers, facts=facts, complete=False).hold.reason == "blocker_unknown"
    while blockers:
        hold = judge(*blockers, facts=facts).hold
        assert hold.reason == order[len(blockers) - 1]
        assert [result.reason for result in hold.blockers] == order[:len(blockers)]
        blockers.pop()
    assert judge().hold is None


def test_started_item_is_held_by_its_mark_only():
    link, mark = issue(OPEN, 5), issue(OPEN, 6)
    waiting, started = (judge(link, mark=mark, mark_event_id=3, started=value) for value in (False, True))
    assert [result.blocker.number for result in waiting.hold.blockers] == [5, 6] and waiting.warning is None
    assert [result.blocker.number for result in started.hold.blockers] == [6]
    assert [result.blocker.number for result in started.warning.blockers] == [5]

    for changes, reason in (({"status": "unread", "complete": False}, "links_unread"),
                            ({"complete": False}, "blocker_unknown")):
        assert judge(**changes).hold == Hold(reason, ())
        unknown = judge(started=True, **changes)
        assert (unknown.hold, unknown.warning) == (None, Hold(reason, ()))

    done = {5: MERGED, 6: {**MERGED, "merge_commit_sha": "c" * 40}}
    assert judge(link, mark=mark, facts=done).required_shas == (MERGE, "c" * 40)
    assert judge(link, mark=mark, facts=done, started=True).required_shas == ("c" * 40,)
    assert judge(link, mark=mark, facts={5: MERGED, 6: MERGED}).required_shas == (MERGE,)
    assert judge(issue(OPEN, repository="x/y", repository_id=8), facts=done).required_shas == ()


@pytest.mark.parametrize("started", [False, True])
def test_unread_mark_holds(started):
    evaluation = judge(mark_event_id=3, started=started)
    assert (evaluation.hold, evaluation.warning) == (Hold("links_unread", ()), None)
    assert judge(mark=issue(COMPLETED), mark_event_id=3, started=started).hold is None


def full() -> Evaluation:
    return judge(issue(OPEN, 5), issue(COMPLETED, 6), mark=issue(REOPENED, 7), mark_event_id=3,
                 facts={6: MERGED, 7: MERGED})


@pytest.mark.parametrize("evaluation", [
    full(),
    judge(status="unread", complete=False, total=None, read_at=None, target=BaseTarget("o/r", None, "main", None)),
    judge(mark_event_id=3, started=True, complete=False),
], ids=["read", "nothing-known", "unread-mark"])
def test_evaluation_survives_json(evaluation):
    stored = {**json.loads(json.dumps(to_json(evaluation))), "source": "poll"}  # the poll adds its own key
    again = from_json(stored)
    assert again == evaluation and again.same_decision(evaluation)
    assert (again.hold, again.warning) == (evaluation.hold, evaluation.warning)


def test_same_decision_sees_each_change():
    before = full()
    link, delivered, mark = before.results
    later = replace(before, observed_at=NOW + timedelta(minutes=1), links=replace(before.links, read_at=NOW))
    assert before.same_decision(later)
    for changes in (
        {"issue": ("o/r", 2)}, {"started": True}, {"mark_event_id": 4}, {"mark_event_id": None},
        *({"target": replace(TARGET, **change)} for change in (
            {"repository": "x/y"}, {"repository_id": None}, {"branch": "main"}, {"head_sha": "c" * 40})),
        {"links": replace(before.links, status="unread")}, {"links": replace(before.links, complete=False)},
        {"results": (link, delivered)},
        {"results": (link, replace(delivered, required_sha="c" * 40), mark)},
        {"results": (replace(link, reason="merge_unproven", rule="3"), delivered, mark)},
        {"results": (link, delivered, replace(mark, blocker=issue(REOPENED, 8)))},
    ):
        assert not before.same_decision(replace(before, **changes)), changes
