import gc
import itertools
import random
import time
from datetime import datetime

import pytest

from app.services.campaign_chain import ChainIssue, build_chain
from app.services.dependency_rules import BaseTarget, BlockerResult, Evaluation
from app.services.issue_links_service import Blocker, IssueLinks

REPOSITORY = "example/project"
NOW = datetime(2026, 12, 1)
ORDER = ("delivered", "under_way", "ready", "blocked", "label_missing", "needs_attention")


def link(number, state="open", reason=None, repository=REPOSITORY):
    return Blocker(repository, 1, number, f"Issue {number}", state, reason)


def issue(number, *blockers, done=False, labels=(), states=("ready",), note=None,
          status="read", complete=True, evaluation=None):
    key = (REPOSITORY, number)
    links = tuple(item if isinstance(item, Blocker) else link(item) for item in blockers)
    return ChainIssue(key, f"Issue {number}", tuple(labels), frozenset(states), done, note, None, None,
                      IssueLinks(key, status, complete, len(links), links, NOW), evaluation)


def decision(number, *results, mark_event_id=None, links=()):
    key = (REPOSITORY, number)
    judged = tuple(
        BlockerResult(blocker, from_mark, reason is None, reason, "5", None)
        for blocker, reason, from_mark in results)
    return Evaluation(key, BaseTarget(REPOSITORY, 1, "main", None), False,
                      IssueLinks(key, "read", True, len(links), links, NOW), mark_event_id, judged, NOW)


def places(chain):
    return {station.issue.key[1]: (station.column, station.lane, station.row) for station in chain.stations}


def columns(chain):
    return {number: place[0] for number, place in places(chain).items()}


def station(chain, number):
    return next(item for item in chain.stations if item.issue.key[1] == number)


def problems(chain, reason):
    return [item for item in chain.problems if item.reason == reason]


@pytest.mark.parametrize("issues, expected, longest", [
    ([issue(1), issue(2, 1), issue(3, 2)], {1: 0, 2: 1, 3: 2}, (1, 2, 3)),
    ([issue(1), issue(2, 1), issue(3, 1), issue(4, 2, 3)], {1: 0, 2: 1, 3: 1, 4: 2}, (1, 2, 4)),
    ([issue(1), issue(2, 1), issue(3), issue(4, 3), issue(5, 4)], {1: 0, 2: 1, 3: 0, 4: 1, 5: 2}, (3, 4, 5)),
    ([issue(1), issue(2, 1), issue(3), issue(4, 2, 3)], {1: 0, 2: 1, 3: 0, 4: 2}, (1, 2, 4)),
], ids=["line", "diamond", "two_chains", "join"])
def test_shapes(issues, expected, longest):
    chain = build_chain(issues, [])
    assert columns(chain) == expected
    assert chain.longest.numbers == longest
    assert chain.longest.length == len(longest)
    assert not chain.longest.incomplete
    drawn = {(item.from_number, item.to_number) for item in chain.links if item.longest}
    assert drawn == set(zip(longest, longest[1:]))


def test_delivered_in_the_middle_joins_but_does_not_count():
    done = {"done": True, "states": ("delivered",)}
    chain = build_chain([issue(1, **done), issue(2, 1), issue(3, 2, **done), issue(4, 3), issue(5, 4, **done)], [])
    assert columns(chain) == {1: 0, 2: 1, 3: 2, 4: 3, 5: 4}
    assert chain.longest.numbers == (2, 3, 4)
    assert chain.longest.length == 2
    assert station(chain, 4).waits_for == ()
    assert build_chain([issue(1, **done), issue(2, 1, **done)], []).longest.numbers == ()


def test_closed_without_delivery_is_drawn_as_delivered_with_its_note():
    closed = issue(1, done=True, states=("delivered",), note="closed_without_delivery")
    chain = build_chain([closed, issue(2, link(1, "closed", "COMPLETED"))], [])
    assert station(chain, 1).state == "delivered"
    assert station(chain, 1).issue.delivery_note == "closed_without_delivery"
    assert columns(chain) == {1: 0, 2: 1}
    assert chain.longest.numbers == (2,)


def test_tie_takes_the_lowest_numbers():
    issues = [issue(9), issue(3, 9), issue(5), issue(7, 5), issue(6, 5), issue(8, 6)]
    for seed in range(20):
        shuffled = random.Random(seed).sample(issues, len(issues))
        chain = build_chain(shuffled, [])
        assert chain.longest.numbers == (5, 6, 8)
        assert chain == build_chain(issues, [])
    behind_a_delivered_one = [issue(1, done=True), issue(2, 1), issue(3, 2), issue(5), issue(6, 5)]
    assert build_chain(behind_a_delivered_one, []).longest.numbers == (2, 3)
    wide = [issue(20), *(issue(number, 20) for number in range(21, 61))]
    assert build_chain(wide, []).longest.numbers == (20, 21)


@pytest.mark.parametrize("low, high", list(itertools.combinations(ORDER, 2)))
def test_state_precedence(low, high):
    chain = build_chain([issue(1, states=(low, high))], [])
    assert chain.stations[0].state == high
    assert chain.stations[0].issue.states == {low, high}


def test_lane_order_and_several_labels():
    chain = build_chain(
        [issue(4, labels=("web",)), issue(2, labels=("web", "api")), issue(1, labels=("api",)),
         issue(3, labels=("docs",))],
        ["api", "web", "api", "ops"])
    assert chain.lanes == ("api", "web", "ops", "Other")
    assert places(chain) == {1: (0, "api", 0), 2: (0, "api", 1), 4: (0, "web", 0), 3: (0, "Other", 0)}
    assert [item.issue.key[1] for item in chain.stations] == [1, 2, 4, 3]
    assert build_chain([issue(1, labels=("api",)), issue(2)], []).lanes == ("Other",)
    assert build_chain([issue(1, labels=("api",))], ["api"]).lanes == ("api",)
    assert build_chain([issue(1)], ["Other"]).lanes == ("Other",)


def test_cycle_and_what_is_behind_it_are_listed():
    chain = build_chain(
        [issue(1), issue(2, 3), issue(3, 2, 1), issue(4, 3), issue(5, 4), issue(6, 6), issue(7, 6, 4), issue(8, 1)], [])
    assert [(item.numbers, item.behind) for item in problems(chain, "cycle")] == [((2, 3), (4, 5, 7)), ((6,), ())]
    assert columns(chain) == {1: 0, 8: 1}
    assert [(item.from_number, item.to_number) for item in chain.links] == [(1, 8)]
    assert chain.longest.numbers == (1, 8)
    assert chain.longest.incomplete


def test_every_issue_appears_exactly_once():
    for seed in range(200):
        chance = random.Random(seed)
        numbers = range(1, chance.randint(1, 25) + 1)
        issues = [issue(n, *chance.sample(numbers, chance.choice([0, 0, 1, 2]) % (len(numbers) + 1)),
                        done=chance.random() < 0.3) for n in numbers]
        chain = build_chain(issues, [])
        listed = [item.issue.key[1] for item in chain.stations]
        for item in problems(chain, "cycle"):
            listed += [*item.numbers, *item.behind]
        assert sorted(listed) == list(numbers), seed


def test_outside_blocker_is_listed_once():
    cancelled = link(91, "closed", "NOT_PLANNED")
    elsewhere = link(91, repository="example/other")
    chain = build_chain([
        issue(1, 90, cancelled, link(92, "closed", "COMPLETED")),
        issue(2, 90, elsewhere, link(93, "closed", "DUPLICATE")),
        issue(3, link(94, "closed", "SOMETHING_NEW")),
        issue(4, 95, done=True),
    ], [])
    assert [(item.blocker.repository, item.blocker.number, item.reason, item.holds) for item in chain.outside] == [
        ("example/other", 91, "blocked", (2,)),
        (REPOSITORY, 90, "blocked", (1, 2)),
        (REPOSITORY, 91, "blocker_cancelled", (1,)),
        (REPOSITORY, 93, "blocker_cancelled", (2,)),
        (REPOSITORY, 94, "blocked", (3,)),
    ]
    assert station(chain, 2).outside == (("example/other", 91), (REPOSITORY, 90), (REPOSITORY, 93))
    assert station(chain, 4).outside == ()
    assert columns(chain) == {1: 0, 2: 0, 3: 0, 4: 0}
    assert [(item.blocker.number, item.numbers) for item in problems(chain, "blocker_cancelled")] == [
        (91, (1,)), (93, (2,))]


def test_the_evaluation_decides_what_holds():
    free, held, marked = link(90), link(91, "closed", "COMPLETED"), link(1, "closed", "COMPLETED")
    evaluation = decision(2, (free, None, False), (held, "merge_unproven", False), (marked, "blocked", True),
                          links=(free, held))
    chain = build_chain([issue(1), issue(2, free, held, evaluation=evaluation),
                         issue(3, held, evaluation=decision(3, (held, "merge_not_in_base", False), links=(held,)))], [])
    assert [(item.blocker.number, item.reason, item.holds) for item in chain.outside] == [
        (91, "merge_unproven", (2, 3))]
    assert station(chain, 2).waits_for == (1,)
    assert columns(chain) == {1: 0, 2: 1, 3: 0}


def test_a_link_and_the_mark_hold_when_one_of_them_is_undone():
    one, two = link(90), link(91)
    evaluation = decision(1, (one, "blocked", False), (one, None, True), (two, None, False), (two, "blocked", True))
    chain = build_chain([issue(1, one, two, evaluation=evaluation)], [])
    assert [item.blocker.number for item in chain.outside] == [90, 91]


def test_a_reopened_delivered_blocker_holds_without_an_evaluation():
    reopened, open_again = link(1, "open", "REOPENED"), link(2, "open")
    outside = link(90, "open", "REOPENED")
    chain = build_chain([issue(1, done=True), issue(2, done=True), issue(3, reopened, open_again, outside)], [])
    assert station(chain, 3).waits_for == (1,)
    assert [(item.blocker.number, item.reason) for item in chain.outside] == [(90, "blocked")]


@pytest.mark.parametrize("issues", [[], [issue(1, 2), issue(2, 1)]], ids=["empty", "all_in_a_cycle"])
def test_without_lane_labels_there_is_one_lane(issues):
    assert build_chain(issues, []).lanes == ("Other",)


def test_unread_links_and_unknown_blockers_stay_visible():
    unreadable_mark = decision(4, mark_event_id=7)
    read_mark = decision(5, (link(90), "blocked", True), mark_event_id=7)
    chain = build_chain([issue(1, status="unread", complete=False), issue(2, complete=False),
                         issue(3, done=True, status="unread"), issue(4, evaluation=unreadable_mark),
                         issue(5, evaluation=read_mark)], [])
    assert [item.numbers for item in problems(chain, "links_unread")] == [(1, 3, 4)]
    assert [item.numbers for item in problems(chain, "blocker_unknown")] == [(2,)]
    assert sorted(columns(chain)) == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("unknown, incomplete", [
    ({"status": "unread"}, True),
    ({"complete": False}, True),
    ({"status": "unread", "complete": False, "done": True, "states": ("delivered",)}, False),
    ({}, False),
], ids=["links_unread", "blocker_unknown", "done_issue", "complete_links"])
def test_the_longest_chain_can_be_longer_when_a_remaining_issue_has_unknown_links(unknown, incomplete):
    chain = build_chain([issue(1, **unknown), issue(2, 1)], [])
    assert chain.longest.incomplete is incomplete


def test_no_issues():
    chain = build_chain([], ["api"])
    assert (chain.lanes, chain.stations, chain.links, chain.outside, chain.problems) == (("api",), (), (), (), ())
    assert chain.longest.numbers == () and not chain.longest.incomplete


def test_large_graph():
    chance = random.Random(1)
    pairs = set((n, n + 1) for n in range(1, 1000))
    while len(pairs) < 5000:
        low, high = sorted(chance.sample(range(1, 1001), 2))
        pairs.add((low, high))
    blockers = {}
    for low, high in pairs:
        blockers.setdefault(high, []).append(low)
    issues = [issue(n, *blockers.get(n, [])) for n in range(1, 1001)]
    # As timeit does: a collection of the heap of the whole test session is not the cost of the chain.
    gc.collect()
    gc.disable()
    try:
        started = time.perf_counter()
        chain = build_chain(issues, ["api"])
        elapsed = time.perf_counter() - started
    finally:
        gc.enable()
    assert elapsed < 1
    assert chain.longest.length == 1000
    assert len(chain.links) == 5000
