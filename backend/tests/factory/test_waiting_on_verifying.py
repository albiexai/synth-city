"""#2140: a verifying item names who it waits on, from facts the factory stored at the current head.

A fact that was not observed, was read for another PR, or cannot be trusted is never read as a known result. The
loader applies the same rules as the acceptance gate and the check watch (V1 review 236).
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, GithubAttemptScopeRevision, GithubHeadReview, GithubRequiredCheckWatch,
    GithubRevisionReview, GithubWorkItem, MailTeamMember, TeamGithubScope,
)
from app.services import factory_projection_service as projection
from app.services.factory_delivery_policy import effective_policy
from app.services.factory_verifying_wait import VerifyingFacts, explain_verifying, load_verifying_facts
from app.services.github_ci_watch_service import _digest

pytestmark = pytest.mark.invariant

NOW = datetime(2026, 9, 30, 12)
HEAD = "a" * 40
REQUIRED = (("backend", "actions"), ("e2e", "actions"))
POLICY = {"required_checks": [{"name": name, "app_slug": slug} for name, slug in REQUIRED]}
GREEN = [{"name": name, "app_slug": slug, "result": "success"} for name, slug in REQUIRED]


def facts(**changes) -> VerifyingFacts:
    """Green checks and a reviewer named on the watch who has not reviewed: the verifier is missing."""
    base = VerifyingFacts(head=HEAD, owner_name="B4", checks=tuple(GREEN), required=REQUIRED,
                          observed_at=NOW - timedelta(seconds=30), unreadable=False, bound_member_id=7, bound_name="V1",
                          verdict=None, verdict_member_id=None, verdict_current=False, settled_member_id=None,
                          settled_current=False, draft=False)
    return replace(base, **changes)


def with_check(result):
    return [GREEN[0], {**GREEN[1], "result": result}]


def waits(**changes):
    result = explain_verifying(facts(**changes), NOW)
    return result.actor, result.reason_code, result.name


ACCEPTED = {"verdict": "accepted", "verdict_member_id": 7, "verdict_current": True}

# Each case differs from the base facts in one deciding fact.
BRANCHES = [
    ("a required check is running", {"checks": with_check("pending")}, ("ci", "checks_running", None)),
    ("changes are requested at this head", {"verdict": "changes_required", "verdict_member_id": 7},
     ("owner", "changes_requested", "B4")),
    ("a required check failed", {"checks": with_check("failure")}, ("owner", "checks_failing", "B4")),
    ("the PR is a draft and no reviewer is asked", {"draft": True, "bound_member_id": None, "bound_name": None},
     ("owner", "pr_draft", "B4")),
    ("checks are green and no one accepted", {}, ("verifier", "verifier_acceptance_missing", "V1")),
    ("the bound reviewer accepted", ACCEPTED, ("unknown", "accepted_awaiting_merge", None)),
    ("a settled revision acceptance counts", {"settled_member_id": 7, "settled_current": True},
     ("unknown", "accepted_awaiting_merge", None)),
    ("an acceptance from a former verifier does not count", {**ACCEPTED, "verdict_current": False},
     ("verifier", "verifier_acceptance_not_current", "V1")),
    ("a settled acceptance from a former verifier does not count", {"settled_member_id": 7, "settled_current": False},
     ("verifier", "verifier_acceptance_not_current", "V1")),
    ("the first verifier accepted and the watch now binds the second",
     {**ACCEPTED, "bound_member_id": 8, "bound_name": "V2"}, ("verifier", "verifier_acceptance_missing", "V2")),
    ("the current head binds no reviewer", {"bound_member_id": None, "bound_name": None},
     ("verifier", "verifier_acceptance_missing", None)),
    ("the bound member is not on the item's team", {"bound_name": None}, ("verifier", "verifier_acceptance_missing", None)),
]


@pytest.mark.parametrize(("case", "changes", "expected"), BRANCHES, ids=[case for case, _, _ in BRANCHES])
def test_each_branch_names_its_actor(case, changes, expected):
    assert waits(**changes) == expected


# A known owner action or a running check is never hidden by check data that is missing (blocker 4).
PRECEDENCE = [
    ("changes requested, observation out of date", {"verdict": "changes_required", "verdict_member_id": 7,
     "observed_at": NOW - timedelta(hours=1)}, ("owner", "changes_requested", "B4")),
    ("changes requested, checks unreadable", {"verdict": "changes_required", "unreadable": True},
     ("owner", "changes_requested", "B4")),
    ("changes requested, no watch matches", {"verdict": "changes_required", "checks": None},
     ("owner", "changes_requested", "B4")),
    ("draft, no review asked, one check has no result", {"draft": True, "bound_member_id": None, "bound_name": None,
     "checks": with_check("unknown")}, ("owner", "pr_draft", "B4")),
    ("draft, no review asked, the matrix is incomplete", {"draft": True, "bound_member_id": None, "bound_name": None,
     "checks": GREEN[:1]}, ("owner", "pr_draft", "B4")),
    ("a running check in an incomplete matrix", {"checks": [GREEN[0], {**GREEN[1], "result": "pending"}][1:]},
     ("ci", "checks_running", None)),
    ("a failed check in an incomplete matrix", {"checks": [{**GREEN[1], "result": "failure"}]},
     ("owner", "checks_failing", "B4")),
    ("a reviewer is still asked, so a draft is not the owner's step", {"draft": True},
     ("verifier", "verifier_acceptance_missing", "V1")),
    ("a draft whose reviewer already answered", {"draft": True, **ACCEPTED}, ("owner", "pr_draft", "B4")),
]


@pytest.mark.parametrize(("case", "changes", "expected"), PRECEDENCE, ids=[case for case, _, _ in PRECEDENCE])
def test_known_actions_come_before_missing_check_data(case, changes, expected):
    assert waits(**changes) == expected


MISSING = [
    ("no head is recorded", {"head": None}, "no_head_recorded"),
    ("no watch row matches this head", {"checks": None}, "checks_not_observed"),
    ("the policy has no required checks", {"required": ()}, "no_required_checks_recorded"),
    ("the last observation is old", {"observed_at": NOW - timedelta(hours=1)}, "checks_observation_stale"),
    ("there is no observation time", {"observed_at": None}, "checks_observation_stale"),
    ("a required check has not reported", {"checks": with_check("unknown")}, "checks_not_reported"),
    ("the unreadable marker is set for this head", {"unreadable": True}, "checks_unreadable"),
    ("a required check has no row", {"checks": GREEN[:1]}, "checks_incomplete"),
    ("a row is malformed next to a success", {"checks": [GREEN[0], {"name": "e2e"}]}, "checks_incomplete"),
    ("a row has an unknown result word", {"checks": [GREEN[0], {**GREEN[1], "result": "great"}]}, "checks_incomplete"),
    ("a check appears twice", {"checks": [*GREEN, GREEN[0]]}, "checks_incomplete"),
    ("a row is not a required check", {"checks": [GREEN[0], {**GREEN[1], "name": "other"}]}, "checks_incomplete"),
]


@pytest.mark.parametrize(("case", "changes", "code"), MISSING, ids=[case for case, _, _ in MISSING])
def test_a_fact_that_was_not_observed_is_not_a_known_result(case, changes, code):
    assert waits(**changes) == ("unknown", code, None)


async def _world(store, db):
    """A verifying item with a current, compatible watch bound to an eligible verifier. Cases then change one fact."""
    row = (await db.execute(select(GithubWorkItem, TeamGithubScope).join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
                            .where(GithubWorkItem.id == store.ids.by_status["verifying"]))).one()
    item, scope = row
    team = await db.get(AgentTeamPreset, scope.preset_id)
    position = store.ids.teams.index(scope.preset_id)
    item.owner_slot_id = store.ids.owners[position]
    item.verification_head_sha, item.pr_number, item.dispatch_nonce = HEAD, 41, "nonce-1"
    item.delivery_policy = POLICY
    item.status_note, item.updated_at = "Verification is running.", NOW
    verifiers = []
    for number in (1, 2):
        slot = AgentTeamSlot(preset_id=team.id, position=10 + number, display_name=f"Verifier {number}", role="Verifier",
                             provider="codex-cli", repo_id="fixture", repo_name="shared", repo_path="/x", launch_options={})
        db.add(slot)
        await db.flush()
        member = MailTeamMember(identity_key=f"verifier-{slot.id}", repo_id="fixture", repo_name="shared", repo_path="/x",
                                display_name=slot.display_name, participant_kind="team_slot", team_preset_id=team.id,
                                team_slot_id=slot.id)
        db.add(member)
        await db.flush()
        verifiers.append(SimpleNamespace(slot=slot, member=member))
    watch = GithubRequiredCheckWatch(work_item_id=item.id, dispatch_nonce="nonce-1", scope_revision=0, pr_number=41,
        head_sha=HEAD, owner_slot_id=item.owner_slot_id, policy_digest=_digest(effective_policy(item, scope)),
        reviewer_member_id=verifiers[0].member.id, checks=GREEN, observed_at=NOW, changed_at=NOW)
    db.add(watch)
    await db.flush()
    return SimpleNamespace(item=item, scope=scope, team=team, watch=watch, v1=verifiers[0], v2=verifiers[1],
                           owner_member=store.ids.members[2 * position + 1],
                           other_member=store.ids.members[2 * (1 - position) + 1])


def _review(w, verdict="accepted", *, member=None, pr=41, head=HEAD, nonce="nonce-1", status="active"):
    return GithubHeadReview(work_item_id=w.item.id, dispatch_nonce=nonce, pr_number=pr, head_sha=head, scope_revision=0,
        reviewer_member_id=member or w.v1.member.id, verdict=verdict, summary="s", evidence_url="https://github.com/x", status=status)


def _revise(db, store, w, *, verdict="accepted", status="consumed", settled=True, submitted=HEAD, watch_pr=None, lease="h"):
    """A scope revision 1 that is complete and submitted at the head, and a revision review of the bound reviewer."""
    async def make():
        w.item.active_scope_revision = 1
        w.watch.scope_revision = 1
        if watch_pr is not None:
            w.watch.pr_number = watch_pr
        revision = GithubAttemptScopeRevision(work_item_id=w.item.id, dispatch_nonce="nonce-1", revision=1,
            owner_slot_id=w.item.owner_slot_id, owner_member_id=w.owner_member, phase="implementation", execution_target="workspace",
            summary="s", allowed_paths=[], allowed_actions=[], allowed_commands=[], prohibited_actions=[], tool_fallbacks={},
            baseline_head_sha="b" * 40, baseline_tree_sha="c" * 40, originating_escalation_reason="x",
            expected_workspace_id=store.ids.workspace, expected_lease_token_hash=lease, max_failed_heads=1, status="completed",
            completed_at=NOW, submitted_head_sha=submitted)
        db.add(revision)
        await db.flush()
        db.add(GithubRevisionReview(work_item_id=w.item.id, revision_id=revision.id, watch_id=w.watch.id, dispatch_nonce="nonce-1",
            head_sha=HEAD, reviewer_member_id=w.v1.member.id, expected_lease_token_hash="h", verdict=verdict, summary="s",
            evidence_url="https://github.com/x", status=status, settled_by_member_id=7 if settled else None))
    return make()


def _disable(w):
    w.v1.slot.enabled = False


def _newer_member(w):
    return MailTeamMember(identity_key="newer", repo_id="fixture", repo_name="shared", repo_path="/x", display_name="New",
                          participant_kind="team_slot", team_preset_id=w.team.id, team_slot_id=w.v1.slot.id,
                          updated_at=datetime.utcnow() + timedelta(days=1))


def _set(obj, **values):
    for key, value in values.items():
        setattr(obj, key, value)


async def _revise_then_disable(db, store, w):
    await _revise(db, store, w)
    _disable(w)


VERIFIER_1 = ("verifier", "verifier_acceptance_missing", "Verifier 1")
NOT_CURRENT = ("verifier", "verifier_acceptance_not_current", "Verifier 1")
ACCEPTED_ROW = ("unknown", "accepted_awaiting_merge", None)
NOT_OBSERVED = ("unknown", "checks_not_observed", None)
DRAFT = {"status_note": "PR #41 is draft. The owner must mark it ready."}
OLD_DRAFT = {**DRAFT, "updated_at": NOW - timedelta(hours=1)}

# Each case changes one stored fact and states what the Work page must say. Blockers 1 to 4 of review 236 are cases.
STORED = [
    ("nothing else is stored: the bound verifier is missing", lambda db, store, w: None, VERIFIER_1),
    ("an active acceptance from the eligible verifier", lambda db, store, w: db.add(_review(w)), ACCEPTED_ROW),
    ("an acceptance from a verifier that is now disabled", lambda db, store, w: (db.add(_review(w)), _disable(w)), NOT_CURRENT),
    ("an acceptance from a member that a newer member replaced", lambda db, store, w: (db.add(_review(w)), db.add(_newer_member(w))),
     NOT_CURRENT),
    ("an acceptance from the owner's own member", lambda db, store, w: db.add(_review(w, member=w.owner_member)), NOT_CURRENT),
    ("an acceptance from the second verifier while the watch binds the first", lambda db, store, w: db.add(_review(w, member=w.v2.member.id)),
     VERIFIER_1),
    ("a superseded review is ignored", lambda db, store, w: db.add(_review(w, "changes_required", status="superseded")), VERIFIER_1),
    ("a review of an older head is ignored", lambda db, store, w: db.add(_review(w, "changes_required", head="b" * 40)), VERIFIER_1),
    ("changes requested at this head", lambda db, store, w: db.add(_review(w, "changes_required")), ("owner", "changes_requested", None)),
    ("changes requested for another PR are ignored", lambda db, store, w: db.add(_review(w, "changes_required", pr=99)), VERIFIER_1),
    ("changes requested in another attempt are ignored", lambda db, store, w: db.add(_review(w, "changes_required", nonce="old")), VERIFIER_1),
    ("a settled revision acceptance from the eligible verifier", lambda db, store, w: _revise(db, store, w), ACCEPTED_ROW),
    ("a settled acceptance from a verifier that is now disabled", _revise_then_disable, NOT_CURRENT),
    ("a revision review that nobody settled", lambda db, store, w: _revise(db, store, w, settled=False), VERIFIER_1),
    ("a settled acceptance for another submitted head", lambda db, store, w: _revise(db, store, w, submitted="b" * 40), VERIFIER_1),
    ("a settled acceptance whose lease differs", lambda db, store, w: _revise(db, store, w, lease="other"), VERIFIER_1),
    ("an open revision review that requires changes",
     lambda db, store, w: _revise(db, store, w, verdict="changes_required", status="active", settled=False),
     ("owner", "changes_requested", None)),
    ("a watch for another PR", lambda db, store, w: _set(w.watch, pr_number=99), NOT_OBSERVED),
    ("a watch for another owner slot", lambda db, store, w: _set(w.watch, owner_slot_id=w.item.owner_slot_id + 99), NOT_OBSERVED),
    ("a watch built for another policy", lambda db, store, w: _set(w.watch, policy_digest="other"), NOT_OBSERVED),
    ("a watch for an older head is ignored", lambda db, store, w: _set(w.watch, head_sha="b" * 40), NOT_OBSERVED),
    ("a green observation, then an unreadable read of this head",
     lambda db, store, w: _set(w.item, checks_unavailable_since=NOW, checks_unavailable_reason="api_error", checks_unavailable_head_sha=HEAD),
     ("unknown", "checks_unreadable", None)),
    ("an unreadable marker of an older head is ignored",
     lambda db, store, w: _set(w.item, checks_unavailable_since=NOW, checks_unavailable_reason="api_error", checks_unavailable_head_sha="b" * 40),
     VERIFIER_1),
    ("a success next to a malformed row", lambda db, store, w: _set(w.watch, checks=[GREEN[0], {"name": "e2e"}]),
     ("unknown", "checks_incomplete", None)),
    ("changes requested while the observation is out of date",
     lambda db, store, w: (db.add(_review(w, "changes_required")), _set(w.watch, observed_at=NOW - timedelta(hours=1))),
     ("owner", "changes_requested", None)),
    ("a draft, no reviewer asked, one check without a result",
     lambda db, store, w: (_set(w.item, **DRAFT), _set(w.watch, reviewer_member_id=None, checks=[GREEN[0], {**GREEN[1], "result": "unknown"}])),
     ("owner", "pr_draft", None)),
    ("a draft while the bound reviewer is still asked", lambda db, store, w: _set(w.item, **DRAFT), VERIFIER_1),
    ("a draft after the bound reviewer answered", lambda db, store, w: (_set(w.item, **DRAFT), db.add(_review(w))), ("owner", "pr_draft", None)),
    ("a draft note that is an hour old is not a draft",
     lambda db, store, w: (_set(w.item, **OLD_DRAFT), _set(w.watch, reviewer_member_id=None)), ("verifier", "verifier_acceptance_missing", None)),
    ("a draft note for another PR is not a draft",
     lambda db, store, w: (_set(w.item, status_note="PR #99 is draft. The owner must mark it ready."),
                           _set(w.watch, reviewer_member_id=None)),
     ("verifier", "verifier_acceptance_missing", None)),
    ("a bound member of the other team has no name", lambda db, store, w: _set(w.watch, reviewer_member_id=w.other_member),
     ("verifier", "verifier_acceptance_missing", None)),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "change", "expected"), STORED, ids=[case for case, _, _ in STORED])
async def test_the_loader_applies_the_gates_to_the_stored_facts(factory_store, case, change, expected):
    async with factory_store.maker() as db:
        world = await _world(factory_store, db)
        outcome = change(db, factory_store, world)
        if hasattr(outcome, "__await__"):
            await outcome
        await db.flush()
        found = (await load_verifying_facts(db, [(world.item, world.scope, world.team)], NOW))[world.item.id]
        result = explain_verifying(found, NOW)
        assert (result.actor, result.reason_code, result.name) == expected, case


@pytest.mark.asyncio
async def test_the_work_page_names_the_owner_for_the_2125_shape(factory_client, factory_store):
    async with factory_store.maker() as db:
        world = await _world(factory_store, db)
        world.item.updated_at = NOW
        world.watch.observed_at = projection.utc_now().replace(tzinfo=None)
        db.add(_review(world, "changes_required"))
        await db.commit()
        item_id = world.item.id
    response = await factory_client.get(f"/api/v1/factory/work-items/{item_id}")
    assert response.status_code == 200, response.text
    waiting = response.json()["work_item"]["waiting"]
    assert (waiting["actor"], waiting["reason_code"]) == ("owner", "changes_requested")
    assert "unknown" not in waiting["actor"] and waiting["name"]


@pytest.mark.asyncio
async def test_the_loader_reads_a_constant_number_of_batches_for_any_number_of_items(factory_store):
    async with factory_store.maker() as db:
        world = await _world(factory_store, db)
        db.add(_review(world))
        await _revise(db, factory_store, world)
        await db.flush()
        every = (await db.execute(select(GithubWorkItem, TeamGithubScope, AgentTeamPreset)
                                  .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
                                  .join(AgentTeamPreset, AgentTeamPreset.id == TeamGithubScope.preset_id)
                                  .where(GithubWorkItem.dispatch_status == "verifying"))).all()
        assert len(every) > 10
        one = [row for row in every if row[0].id == world.item.id]
        counts = []
        for rows in (one, every):
            factory_store.statements.clear()
            assert world.item.id in await load_verifying_facts(db, rows, NOW)
            counts.append(len(factory_store.statements))
        assert counts[0] == counts[1] <= 6
