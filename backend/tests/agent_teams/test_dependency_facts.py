"""DP-D5b: what the factory's own records say about a blocker, and what the rules make of it.

Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from app.models.database import GithubRepositoryName, GithubWorkItem
from app.services.delivery_records import PullOutcome
from app.services.dependency_facts import ProofRound, load_facts
from app.services.dependency_rules import BaseTarget, evaluate
from app.services.factory_audit_service import record_event
from app.services.issue_links_service import Blocker, IssueLinks
from tests.agent_teams.test_delivery_records import (
    CLOSED, JANUARY, MERGED, OTHER_SHA, SCHEDULER, SHA, _delete_teams, _fact, _item, _merge, _save, _supersede)
from tests.agent_teams.test_repository_identity import store  # noqa: F401 - the fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

APP, OTHER = 1, 2  # GitHub's numbers of two repositories
TARGET = BaseTarget("acme/app", APP, "main", "f" * 40)
OPEN, COMPLETED = ("open", None), ("closed", "COMPLETED")
UNREADABLE, STILL_OPEN = PullOutcome("unreadable", None, None), PullOutcome("open", None, None)
REDACTED = "acme/customer-application-platform-services-2026"  # the ledger does not store this name
DONE_BY_RULE_4, UNPROVEN = ("4", None, None), ("3", "merge_unproven", None)
MERGE_TO_COMPARE = ("3", "merge_unproven", SHA)  # the merge is known; what is missing is the comparison


def blocker(state=COMPLETED, repository="acme/app", repository_id=APP):
    return Blocker(repository, repository_id, 40, "Blocker", *state)


async def judge(store, *blockers, **read):  # noqa: F811
    """Judge the blockers as links of acme/app#1. ``read``: what this round read, for example ``pull_7=CLOSED``."""
    names = {"pull": blockers[0].repository, "elsewhere": "acme/elsewhere"}
    proofs = ProofRound({(names[name[:-2]], int(name[-1])): outcome for name, outcome in read.items()},
                        # GitHub says that no other pull request closed an issue.
                        closing={(each.repository, each.number): () for each in blockers})
    async with store() as db:
        facts = await load_facts(db, blockers, TARGET, proofs)
        assert not db.new and not db.dirty
    links = IssueLinks(("acme/app", 1), "read", True, len(blockers), blockers, JANUARY)
    return evaluate(links.issue, TARGET, links, None, facts, started=False, observed_at=JANUARY).results


async def decide(store, state=COMPLETED, repository="acme/app", repository_id=APP, **read):  # noqa: F811
    """The rule, the reason and the merge that is needed. Without a reason the blocker is done."""
    result, = await judge(store, blocker(state, repository, repository_id), **read)
    assert not result.link_unverified
    return result.rule, result.reason, result.required_sha


async def _names(store, **numbers):  # noqa: F811
    async with store.begin() as db:
        db.add_all(GithubRepositoryName(name=name, repository_id=number, checked_at=datetime.utcnow())
                   for name, number in numbers.items())


async def _change(store, item_id, **values):  # noqa: F811
    async with store.begin() as db:
        for name, value in values.items():
            setattr(await db.get(GithubWorkItem, item_id), name, value)


async def test_blocker_on_another_team(store):  # noqa: F811
    await _item(store, status="completed", number=41)
    item_id = await _item(store, status="in_progress")  # each item has its own team
    for state in (OPEN, COMPLETED):
        assert await decide(store, state) == ("2", "blocked", None)
    await _change(store, item_id, dispatch_status="completed")
    assert await decide(store) == DONE_BY_RULE_4


@pytest.mark.parametrize("commit", [SHA, None], ids=["known commit", "unknown commit"])
async def test_delivery_of_a_deleted_team(store, commit):  # noqa: F811
    await _merge(store, await _item(store, pull=7), 7, at=JANUARY, commit=commit)
    await _delete_teams(store)
    # Without a comparison a merge in the repository of the target never releases an item.
    assert await decide(store) == await decide(store, OPEN) == ("3", "merge_unproven", commit)
    # What this round read completes the record, also before it is stored.
    assert await decide(store, pull_7=MERGED) == MERGE_TO_COMPARE


async def test_deferred_item_is_not_done(store):  # noqa: F811
    item_id = await _item(store, status="cancelled")
    async with store.begin() as db:
        await record_event(db, event_kind="stopped_work_item_ended", source="fixture", occurred_at=JANUARY,
                           actor=SCHEDULER, item_id=item_id, after_values={"outcome": "deferred"})
    assert await decide(store, OPEN) == ("5", "blocked", None)


async def test_replaced_item_is_not_unfinished(store):  # noqa: F811
    item_id = await _item(store, status="escalated")
    assert await decide(store) == ("2", "blocked", None)
    await _change(store, item_id, milestone_replaced_at=JANUARY)
    assert await decide(store) == DONE_BY_RULE_4


async def test_retried_item_is_not_done(store):  # noqa: F811
    item_id = await _item(store, pull=7)
    await _merge(store, item_id, 7, at=JANUARY, commit=SHA)
    await _change(store, item_id, dispatch_status="pending", pr_number=None)
    assert await decide(store) == ("2", "blocked", None)


async def test_other_repository_is_done_by_its_merge(store):  # noqa: F811
    await _names(store, **{"acme/app": APP, "acme/lib": OTHER})
    await _merge(store, await _item(store, pull=7, repository="Acme/Lib"), 7, at=JANUARY)
    assert await decide(store, OPEN, "acme/lib", OTHER) == ("3", None, None)
    # The same issue number in the repository of the target has no record.
    assert await decide(store, OPEN) == ("5", "blocked", None)


async def test_newest_delivery_decides(store):  # noqa: F811
    item_id = await _item(store, pull=7)
    await _merge(store, item_id, 7, at=JANUARY, commit=SHA)
    await _supersede(store, item_id, 9)  # its merge has the commit OTHER_SHA and is observed after January
    assert await decide(store) == ("3", "merge_unproven", OTHER_SHA)
    # A superseded end does not say that an open issue is done.
    assert await decide(store, OPEN) == ("5", "blocked", None)
    await _merge(store, item_id, 8, at=datetime.utcnow() + timedelta(days=1), commit=SHA)
    assert await decide(store, OPEN) == MERGE_TO_COMPARE


@pytest.mark.parametrize("stored", [True, False], ids=["stored outcome", "delivery fact"])
async def test_a_stored_close_needs_a_new_reading(store, stored):  # noqa: F811
    item_id = await _item(store, pull=7)
    if stored:
        assert await decide(store) == UNPROVEN
        await _save(store, 7, CLOSED)
    else:
        await _fact(store, item_id, "closed_without_delivery", "pr_closed_unmerged", pull=7)
    # The pull request can have been reopened and merged since then.
    assert await decide(store) == UNPROVEN
    for outcome in (STILL_OPEN, UNREADABLE):
        assert await decide(store, pull_7=outcome) == UNPROVEN
    assert await decide(store, pull_8=CLOSED) == await decide(store, elsewhere_7=CLOSED) == UNPROVEN
    assert await decide(store, pull_7=CLOSED) == DONE_BY_RULE_4
    assert await decide(store, pull_7=MERGED) == MERGE_TO_COMPARE
    # Another session stores the merge after this round read the close.
    await _save(store, 7, MERGED)
    assert await decide(store, pull_7=CLOSED) == await decide(store) == MERGE_TO_COMPARE


@pytest.mark.parametrize("older", [False, True], ids=["alone", "with an older delivery"])
async def test_two_different_merges_are_unresolved(store, older):  # noqa: F811
    """In another repository a delivery is enough, so an older one would release the item."""
    item_id = await _item(store, pull=7, repository="Acme/Lib")
    await _names(store, **{"acme/lib": OTHER})
    if older:
        await _merge(store, item_id, 6, at=JANUARY - timedelta(days=30), commit="c" * 40)
    await _save(store, 7, MERGED, "acme/lib")
    another = PullOutcome("merged", OTHER_SHA, JANUARY)
    for read, reason in (({}, None), ({"pull_7": MERGED}, None), ({"pull_7": another}, "merge_unproven")):
        assert (await decide(store, COMPLETED, "acme/lib", OTHER, **read))[1] == reason


@pytest.mark.parametrize("agree", [True, False], ids=["same commit", "two commits"])
@pytest.mark.parametrize("reports", [
    "delivery, then end", "end, then delivery", "end of another issue", "end in another repository",
    "outcomes without a link"])
async def test_all_reports_of_a_merge_are_compared(store, reports, agree):  # noqa: F811
    """A delivery in another repository releases the item, but not if any two reports of one merge disagree."""
    await _names(store, **{"acme/lib": OTHER, REDACTED: OTHER, "acme/elsewhere": 3})
    read = {}
    if reports == "outcomes without a link":
        await _merge(store, await _item(store, pull=7, repository=REDACTED), 7, at=JANUARY)
        await _delete_teams(store)
        await _save(store, 7, MERGED, "acme/lib")
        read["pull_7"] = MERGED if agree else PullOutcome("merged", OTHER_SHA, JANUARY)
        await _merge(store, await _item(store, repository="Acme/Lib"), 8, at=JANUARY + timedelta(days=30))
    else:
        ended = await _item(store, repository="Acme/Elsewhere" if "repository" in reports else "Acme/Lib",
                            number=41 if "issue" in reports else 40)
        delivered = await _item(store, repository="Acme/Lib")
        for step in ("delivery", "end") if reports == "delivery, then end" else ("end", "delivery"):
            if step == "end":
                await _supersede(store, ended, 7)  # with the commit OTHER_SHA
            else:
                await _merge(store, delivered, 7, at=JANUARY, commit=OTHER_SHA if agree else SHA)
    await _delete_teams(store)
    released = agree or "repository" in reports
    assert (await decide(store, COMPLETED, "acme/lib", OTHER, **read))[1] == (None if released else "merge_unproven")


@pytest.mark.parametrize("stored_as", ["acme/app", "acme/old"], ids=["read after the rename", "read before it"])
async def test_renamed_repository_is_found(store, stored_as):  # noqa: F811
    """The records of the factory have the old name. GitHub's links have the new one."""
    item_id = await _item(store, pull=7, repository="Acme/Old", status="in_progress")
    # As long as nobody knows that the names are one repository, its records can only make the item wait.
    assert await decide(store) == ("3", "repository_unresolved", None)
    await _names(store, **{"acme/app": APP, "acme/old": APP})
    assert await decide(store) == ("2", "blocked", None)
    await _change(store, item_id, dispatch_status="completed")
    assert await decide(store) == UNPROVEN
    assert await decide(store, pull_7=CLOSED) == DONE_BY_RULE_4
    # The outcome was read for another issue of the same pull request.
    await _save(store, 7, MERGED, stored_as, number=41)
    assert await decide(store) == MERGE_TO_COMPARE
    # Reports of one merge under both names are one record, also when they disagree about the commit.
    await _merge(store, item_id, 7, at=JANUARY, commit=OTHER_SHA)
    assert await decide(store) == UNPROVEN


async def test_name_that_changed_hands_between_two_readings(store):  # noqa: F811
    await _names(store, **{"acme/app": APP})
    results = await judge(store, blocker(), blocker(repository_id=OTHER))
    assert [(each.rule, each.reason) for each in results] == [("3", "repository_unresolved")] * 2
    results = await judge(store, blocker(), blocker(repository_id=None))
    assert [each.done for each in results] == [True, True]


@pytest.mark.parametrize("renamed", [False, True])
async def test_merge_without_a_verified_link_holds_and_says_so(store, renamed):  # noqa: F811
    """The record with the redacted name can be about another repository, whose pull request 7 is another change."""
    current = "acme/app" if renamed else REDACTED
    await _names(store, **{current: APP, REDACTED: APP})
    # The item is the exact link. Only its events stay when the team is deleted.
    await _merge(store, await _item(store, pull=7, repository=REDACTED), 7, at=JANUARY)
    await _delete_teams(store)

    async def result(**read):
        each, = await judge(store, blocker(repository=current), **read)
        return each.reason, each.link_unverified

    assert await result() == await result(pull_7=UNREADABLE) == ("merge_unproven", False)
    assert await result(pull_7=MERGED) == ("merge_unproven", True)
    assert await result(pull_7=CLOSED) == (None, False)
    # The stored outcome names the issue, but only because the redacted record did.
    await _save(store, 7, MERGED, current)
    assert await result() == ("merge_unproven", True)
    await _item(store, pull=8, repository=REDACTED)  # not read yet, so the link is not the only thing that is missing
    assert await result() == ("merge_unproven", False)
    await _item(store, pull=7, repository=REDACTED)
    assert await decide(store, repository=current) == MERGE_TO_COMPARE


@pytest.mark.parametrize("old_name, change", [
    (REDACTED, "conflict"), ("acme/old", "conflict"), (REDACTED, "no number"), ("acme/old", "no number"),
    (REDACTED, "none")])
async def test_stored_outcome_is_no_link_without_its_record(store, old_name, change):  # noqa: F811
    """Only a record under the old name named the pull request, and it proves nothing or stops counting."""
    await _names(store, **{"acme/lib": OTHER, old_name: OTHER})
    await _merge(store, await _item(store, pull=7, repository=old_name), 7, at=JANUARY)
    await _delete_teams(store)
    await _save(store, 7, MERGED, "acme/lib")
    async with store.begin() as db:
        if change == "conflict":
            (await db.get(GithubRepositoryName, old_name)).conflict = True
        elif change == "no number":
            await db.delete(await db.get(GithubRepositoryName, "acme/lib"))
    waiting, released = ("merge_unproven", True), ("repository_unresolved" if change == "no number" else None, False)

    async def result():
        number = None if change == "no number" else OTHER
        each, = await judge(store, blocker(repository="acme/lib", repository_id=number))
        return each.reason, each.link_unverified

    assert await result() == waiting
    # A delivery decides only if it is certainly the newer merge.
    item_id = await _item(store, repository="Acme/Lib")
    for pull, merged_at, expected in (
            (6, None, waiting), (6, JANUARY - timedelta(days=30), waiting), (8, JANUARY, waiting),
            (9, JANUARY + timedelta(days=30), released)):
        await _merge(store, item_id, pull, at=merged_at, source=f"observer {merged_at}")
        assert await result() == expected, pull


async def test_loads_on_a_v461_schema(store):  # noqa: F811
    await _merge(store, await _item(store, pull=7), 7, at=JANUARY, commit=SHA)
    async with store.begin() as db:
        await db.execute(text("DROP TABLE github_repository_names"))
        for column in ("first_brief_at", "unstarted_attempt"):
            await db.execute(text(f"ALTER TABLE github_work_items DROP COLUMN {column}"))
    assert await decide(store) == MERGE_TO_COMPARE
