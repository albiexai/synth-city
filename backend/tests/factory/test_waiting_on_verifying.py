"""#2140: a verifying item names who it waits on, from facts the factory stored at the current head.

A fact that was not observed (no head, no watch, no check report) is never read as a known result.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.models.database import (
    GithubHeadReview, GithubRequiredCheckWatch, GithubRevisionReview, GithubWorkItem, TeamGithubScope,
)
from app.services import factory_projection_service as projection
from app.services.factory_projection_service import VerifyingFacts, explain_verifying

pytestmark = pytest.mark.invariant

NOW = datetime(2026, 9, 30, 12)
HEAD = "a" * 40
GREEN = [{"name": "backend", "app_slug": "actions", "result": "success"}, {"name": "e2e", "app_slug": "actions", "result": "success"}]


def facts(**changes) -> VerifyingFacts:
    """Green checks, a reviewer named on the watch who has not reviewed, no draft: the verifier is missing."""
    base = VerifyingFacts(head=HEAD, checks=GREEN, checks_observed_at=NOW - timedelta(seconds=30), reviewer_member_id=7,
                          reviewer_name="V1", verdicts=(), draft=False, owner_name="B4")
    return replace(base, **changes)


def with_check(result):
    return [GREEN[0], {**GREEN[1], "result": result}]


def waits(**changes):
    result = explain_verifying(facts(**changes), NOW)
    return result.actor, result.reason_code, result.name


# Each case differs from the base facts in one deciding fact.
BRANCHES = [
    ("a required check is running", {"checks": with_check("pending")}, ("ci", "checks_running", None)),
    ("changes are requested at this head", {"verdicts": (("changes_required", 7),)}, ("owner", "changes_requested", "B4")),
    ("a required check failed", {"checks": with_check("failure")}, ("owner", "checks_failing", "B4")),
    ("the PR is a draft and no reviewer is asked", {"draft": True, "reviewer_member_id": None, "reviewer_name": None},
     ("owner", "pr_draft", "B4")),
    ("checks are green and no one accepted", {}, ("verifier", "verifier_acceptance_missing", "V1")),
    ("the bound reviewer accepted", {"verdicts": (("accepted", 7),)}, ("unknown", "accepted_awaiting_merge", None)),
]


@pytest.mark.parametrize(("case", "changes", "expected"), BRANCHES, ids=[case for case, _, _ in BRANCHES])
def test_each_branch_names_its_actor(case, changes, expected):
    assert waits(**changes) == expected


def test_green_checks_and_changes_requested_name_the_owner_not_the_checks():
    # The shape of #2079 (PR #2125): all required checks green, one blocking change requested.
    assert waits(verdicts=(("changes_required", 7),))[:2] == ("owner", "changes_requested")


def test_a_draft_waits_on_the_owner_only_when_no_review_is_still_asked_for():
    asked = waits(draft=True)  # a reviewer is bound and has not reviewed: the verifier is next, not the owner
    assert asked[:2] == ("verifier", "verifier_acceptance_missing")
    assert waits(draft=True, verdicts=(("accepted", 7),))[:2] == ("owner", "pr_draft")


@pytest.mark.parametrize(("case", "changes", "code"), [
    ("no head is recorded", {"head": None}, "no_head_recorded"),
    ("no watch row matches this head", {"checks": None}, "checks_not_observed"),
    ("the watch has no required checks", {"checks": []}, "no_required_checks_recorded"),
    ("the last observation is old", {"checks_observed_at": NOW - timedelta(hours=1)}, "checks_observation_stale"),
    ("a required check has not reported", {"checks": with_check("unknown")}, "checks_not_reported"),
], ids=lambda value: value if isinstance(value, str) and " " in value else None)
def test_a_fact_that_was_not_observed_is_not_a_known_result(case, changes, code):
    assert waits(**changes) == ("unknown", code, None)


@pytest.mark.parametrize(("case", "changes", "name"), [
    ("the current head binds no reviewer", {"reviewer_member_id": None, "reviewer_name": None}, None),
    ("the bound member is not on the item's team", {"reviewer_name": None}, None),
    ("the first verifier accepted and the watch now binds the second (a security item)",
     {"reviewer_member_id": 8, "reviewer_name": "V1", "verdicts": (("accepted", 7),)}, "V1"),
], ids=lambda value: value if isinstance(value, str) and " " in value else None)
def test_a_verifier_is_named_only_on_current_head_evidence(case, changes, name):
    assert waits(**changes) == ("verifier", "verifier_acceptance_missing", name)


async def _verifying_item(store, db):
    row = (await db.execute(select(GithubWorkItem, TeamGithubScope).join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
                            .where(GithubWorkItem.id == store.ids.by_status["verifying"]))).one()
    item, scope = row
    item.verification_head_sha, item.pr_number, item.dispatch_nonce = HEAD, 41, "nonce-1"
    item.status_note, item.updated_at = "PR #41 is draft. The owner must mark it ready.", NOW
    return item, scope


def _member_of(store, scope):
    """The Owner slot's member on the scope's own team. A member of the other team has no name."""
    return store.ids.members[2 * store.ids.teams.index(scope.preset_id) + 1]


def _team(store, scope):
    return type("Team", (), {"id": scope.preset_id})()


def _watch(item, reviewer, head=HEAD, checks=GREEN):
    return GithubRequiredCheckWatch(work_item_id=item.id, dispatch_nonce="nonce-1", scope_revision=0, pr_number=41, head_sha=head,
        owner_slot_id=1, policy_digest="d", reviewer_member_id=reviewer, checks=checks, observed_at=NOW, changed_at=NOW)


def _review(item, reviewer, verdict, head=HEAD, status="active"):
    return GithubHeadReview(work_item_id=item.id, dispatch_nonce="nonce-1", pr_number=41, head_sha=head, scope_revision=0,
        reviewer_member_id=reviewer, verdict=verdict, summary="s", evidence_url="https://github.com/x", status=status)


# Each case changes one stored fact and states what the loader must read from it.
LOADER_CASES = [
    ("a watch for an older head is ignored", lambda db, item, who: db.add(_watch(item, who, head="b" * 40, checks=with_check("pending"))),
     lambda found, who: found.checks == GREEN),
    ("a superseded review is ignored", lambda db, item, who: db.add(_review(item, who, "changes_required", status="superseded")),
     lambda found, who: found.verdicts == ()),
    ("a review of an older head is ignored", lambda db, item, who: db.add(_review(item, who, "changes_required", head="b" * 40)),
     lambda found, who: found.verdicts == ()),
    ("an active review at this head counts", lambda db, item, who: db.add(_review(item, who, "accepted")),
     lambda found, who: found.verdicts == (("accepted", who),)),
    ("a draft note that is an hour old is not a draft", lambda db, item, who: setattr(item, "updated_at", NOW - timedelta(hours=1)),
     lambda found, who: not found.draft),
    ("a draft note for another PR is not a draft", lambda db, item, who: setattr(item, "status_note", "PR #99 is draft. The owner must mark it ready."),
     lambda found, who: not found.draft),
    ("a fresh draft note for this PR is a draft", lambda db, item, who: None, lambda found, who: found.draft),
    ("the reviewer is named from the item's own team", lambda db, item, who: None,
     lambda found, who: found.reviewer_member_id == who and found.reviewer_name == "Owner"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "change", "holds"), LOADER_CASES, ids=[case for case, _, _ in LOADER_CASES])
async def test_the_loader_reads_the_stored_facts_at_the_current_head(factory_store, case, change, holds):
    async with factory_store.maker() as db:
        item, scope = await _verifying_item(factory_store, db)
        reviewer = _member_of(factory_store, scope)
        db.add(_watch(item, reviewer))
        change(db, item, reviewer)
        await db.flush()
        found = (await projection.verifying_facts(db, [(item, scope, _team(factory_store, scope))], NOW))[item.id]
        assert holds(found, reviewer), case


@pytest.mark.asyncio
async def test_a_revision_review_at_the_head_counts(factory_store):
    async with factory_store.maker() as db:
        item, scope = await _verifying_item(factory_store, db)
        reviewer = _member_of(factory_store, scope)
        watch = _watch(item, reviewer)
        db.add(watch)
        await db.flush()
        db.add(GithubRevisionReview(work_item_id=item.id, revision_id=factory_store.ids.revision, watch_id=watch.id, dispatch_nonce="nonce-1",
            head_sha=HEAD, reviewer_member_id=reviewer, expected_lease_token_hash="h", verdict="changes_required",
            summary="s", evidence_url="https://github.com/x"))
        await db.flush()
        found = (await projection.verifying_facts(db, [(item, scope, _team(factory_store, scope))], NOW))[item.id]
        assert found.verdicts == (("changes_required", reviewer),)


@pytest.mark.asyncio
async def test_the_work_page_names_the_owner_for_the_2125_shape(factory_client, factory_store):
    async with factory_store.maker() as db:
        item, scope = await _verifying_item(factory_store, db)
        item.updated_at = NOW
        reviewer = _member_of(factory_store, scope)
        db.add_all([
            GithubRequiredCheckWatch(work_item_id=item.id, dispatch_nonce="nonce-1", scope_revision=0, pr_number=41, head_sha=HEAD,
                owner_slot_id=1, policy_digest="d", reviewer_member_id=reviewer, checks=GREEN,
                observed_at=projection.utc_now().replace(tzinfo=None), changed_at=NOW),
            GithubHeadReview(work_item_id=item.id, dispatch_nonce="nonce-1", pr_number=41, head_sha=HEAD, scope_revision=0,
                reviewer_member_id=reviewer, verdict="changes_required", summary="s", evidence_url="https://github.com/x"),
        ])
        await db.commit()
        item_id = item.id
    response = await factory_client.get(f"/api/v1/factory/work-items/{item_id}")
    assert response.status_code == 200, response.text
    waiting = response.json()["work_item"]["waiting"]
    assert (waiting["actor"], waiting["reason_code"]) == ("owner", "changes_requested")
    assert "unknown" not in waiting["actor"] and waiting["name"]
