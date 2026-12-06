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
    GithubOwnerObservationPause, GithubRevisionReview, GithubWorkItem, GithubWorkspace, MailTeamMember, TeamGithubScope,
)
from app.services import factory_projection_service as projection
from app.services.factory_delivery_policy import effective_policy
from app.services.factory_verifying_wait import VerifyingFacts, explain_verifying, load_verifying_facts
from app.services.github_approval_service import github_approval_service
from app.services.github_ci_watch_service import _digest

pytestmark = pytest.mark.invariant

NOW = datetime(2026, 9, 30, 12)
HEAD = "a" * 40
REQUIRED = (("backend", "github-actions"), ("e2e", "github-actions"))
POLICY = {"required_checks": [{"name": name, "app_slug": slug} for name, slug in REQUIRED]}
GREEN = [{"name": name, "app_slug": slug, "result": "success"} for name, slug in REQUIRED]


def facts(**changes) -> VerifyingFacts:
    """Green checks and a current reviewer named on the watch who has not answered: the verifier is missing."""
    base = VerifyingFacts(head=HEAD, checks=tuple(GREEN), required=REQUIRED, observed_at=NOW - timedelta(seconds=30),
                          unreadable=False, bound_member_id=7, bound_current=True, bound_name="V1", changes_requested=False,
                          head_accepted=(), head_declined=False, settled=(), open_accepted=(), blocking_negative_review=False,
                          negative_state=None, settle_ok=True, draft=False, owner_name="B4", leader_name="L1")
    return replace(base, **changes)


def with_check(result):
    return [GREEN[0], {**GREEN[1], "result": result}]


def waits(**changes):
    result = explain_verifying(facts(**changes), NOW)
    return result.actor, result.reason_code, result.name


ACCEPTED = {"head_accepted": ((7, True),)}
UNAVAILABLE = {"bound_current": False, "bound_name": None}
NO_REVIEWER = {"bound_member_id": None, "bound_current": False, "bound_name": None}
ACCEPTED_ROW = ("unknown", "accepted_awaiting_merge", None)
LEADER_SETTLES = ("leader", "revision_acceptance_unsettled", "L1")
GONE = ("leader", "reviewer_unavailable", "L1")
RECORDED = ("unknown", "acceptance_recorded_not_settled", None)

# Each case differs from the base facts in one deciding fact.
BRANCHES = [
    ("a required check is running", {"checks": with_check("pending")}, ("ci", "checks_running", None)),
    ("changes are requested at this head", {"changes_requested": True}, ("owner", "changes_requested", "B4")),
    ("a required check failed", {"checks": with_check("failure")}, ("owner", "checks_failing", "B4")),
    ("the PR is a draft and no reviewer is asked", {"draft": True, **NO_REVIEWER}, ("owner", "pr_draft", "B4")),
    ("checks are green and no one accepted", {}, ("verifier", "verifier_acceptance_missing", "V1")),
    ("the bound reviewer accepted", ACCEPTED, ACCEPTED_ROW),
    ("a settled revision acceptance counts", {"settled": ((7, True),)}, ACCEPTED_ROW),
    ("an acceptance from a reviewer that is not current does not count", {"head_accepted": ((9, False),)},
     ("verifier", "verifier_acceptance_not_current", "V1")),
    ("a settled acceptance from a reviewer that is not current does not count", {"settled": ((9, False),)},
     ("verifier", "verifier_acceptance_not_current", "V1")),
    ("the bound reviewer can no longer act", {"head_accepted": ((7, False),), **UNAVAILABLE}, GONE),
    ("the first verifier accepted and the watch now binds the second",
     {**ACCEPTED, "bound_member_id": 8, "bound_name": "V2"}, ("verifier", "verifier_acceptance_missing", "V2")),
    ("the head has no reviewer bound", NO_REVIEWER, ("verifier", "verifier_acceptance_missing", None)),
    ("the bound reviewer's acceptance waits for the Leader", {"open_accepted": ((7, True),)}, LEADER_SETTLES),
    ("an open acceptance and the binding was cleared", {**NO_REVIEWER, "open_accepted": ((9, True),)}, GONE),
    ("a settlement outstanding comes before a head acceptance of the same reviewer", {**ACCEPTED, "open_accepted": ((7, True),)},
     LEADER_SETTLES),
    ("a settlement outstanding comes before a settled acceptance of the same reviewer",
     {"settled": ((7, True),), "open_accepted": ((7, True),)}, LEADER_SETTLES),
    ("an open negative review blocks the settlement", {"open_accepted": ((7, True),), "blocking_negative_review": True},
     ("leader", "revision_negative_review_open", "L1")),
    ("an open negative review blocks it after a head acceptance too",
     {**ACCEPTED, "open_accepted": ((7, True),), "blocking_negative_review": True}, ("leader", "revision_negative_review_open", "L1")),
    ("an open negative review changes nothing without a settlement outstanding", {"blocking_negative_review": True},
     ("verifier", "verifier_acceptance_missing", "V1")),
    ("an open negative review changes nothing after a head acceptance", {**ACCEPTED, "blocking_negative_review": True}, ACCEPTED_ROW),
    ("a negative review nobody can dispose of, the reviewer is still eligible", {"negative_state": "reviewer_unbound"},
     ("leader", "revision_negative_review_reviewer_unbound", "L1")),
    ("a negative review nobody can dispose of, the reviewer can no longer act", {"negative_state": "unresolvable"},
     ("leader", "revision_negative_review_unresolvable", "L1")),
    ("an undisposable negative review with a settlement outstanding is a blocked settlement",
     {"negative_state": "reviewer_unbound", "open_accepted": ((7, True),), "blocking_negative_review": True},
     ("leader", "revision_negative_review_open", "L1")),
    ("an undisposable negative review comes after a running check", {"negative_state": "unresolvable", "checks": with_check("pending")},
     ("ci", "checks_running", None)),
    ("an undisposable negative review comes after a failed check", {"negative_state": "unresolvable", "checks": with_check("failure")},
     ("owner", "checks_failing", "B4")),
    ("the stored requirements of the settlement do not hold", {"open_accepted": ((7, True),), "settle_ok": False}, RECORDED),
    ("the stored requirements do not hold and another reviewer accepted at the head",
     {"head_accepted": ((9, True),), "open_accepted": ((7, True),), "settle_ok": False}, RECORDED),
    ("the stored requirements do not hold and the open acceptance is another reviewer's",
     {"open_accepted": ((9, True),), "settle_ok": False}, ("verifier", "verifier_acceptance_missing", "V1")),
    ("the stored requirements do not hold and the head was accepted", {**ACCEPTED, "open_accepted": ((7, True),), "settle_ok": False},
     ACCEPTED_ROW),
    ("a matched negative review still goes to the owner first",
     {"open_accepted": ((7, True),), "blocking_negative_review": True, "changes_requested": True}, ("owner", "changes_requested", "B4")),
    ("another reviewer accepted at the head and the bound reviewer's acceptance waits",
     {"head_accepted": ((9, True),), "open_accepted": ((7, True),)}, LEADER_SETTLES),
    ("another reviewer accepted at the head and the bound reviewer's acceptance was settled",
     {"head_accepted": ((9, True),), "settled": ((7, True),)}, ACCEPTED_ROW),
    ("another reviewer accepted and the bound reviewer has not answered", {"head_accepted": ((9, True),)},
     ("verifier", "verifier_acceptance_missing", "V1")),
    ("an open acceptance of another reviewer does not answer for the bound one", {"open_accepted": ((9, True),)},
     ("verifier", "verifier_acceptance_missing", "V1")),
    ("an open acceptance from a reviewer that is not current", {"open_accepted": ((9, False),)},
     ("verifier", "verifier_acceptance_not_current", "V1")),
    ("the head review did not accept and a settled acceptance exists", {"head_declined": True, "settled": ((7, True),)},
     ("verifier", "verifier_acceptance_missing", "V1")),
]


@pytest.mark.parametrize(("case", "changes", "expected"), BRANCHES, ids=[case for case, _, _ in BRANCHES])
def test_each_branch_names_its_actor(case, changes, expected):
    assert waits(**changes) == expected


# A known owner action or a running check is never hidden by check data that is missing (blocker 4 of review 236).
PRECEDENCE = [
    ("changes requested, observation out of date", {"changes_requested": True, "observed_at": NOW - timedelta(hours=1)},
     ("owner", "changes_requested", "B4")),
    ("changes requested, checks unreadable", {"changes_requested": True, "unreadable": True}, ("owner", "changes_requested", "B4")),
    ("changes requested, no watch matches", {"changes_requested": True, "checks": None}, ("owner", "changes_requested", "B4")),
    ("draft, no review asked, one check has no result", {"draft": True, **NO_REVIEWER, "checks": with_check("unknown")},
     ("owner", "pr_draft", "B4")),
    ("draft, no review asked, the matrix is incomplete", {"draft": True, **NO_REVIEWER, "checks": GREEN[:1]},
     ("owner", "pr_draft", "B4")),
    ("a running check in an incomplete matrix", {"checks": [{**GREEN[1], "result": "pending"}]}, ("ci", "checks_running", None)),
    ("a failed check in an incomplete matrix", {"checks": [{**GREEN[1], "result": "failure"}]}, ("owner", "checks_failing", "B4")),
    ("a reviewer is still asked, so a draft is not the owner's step", {"draft": True},
     ("verifier", "verifier_acceptance_missing", "V1")),
    ("a draft whose reviewer already answered", {"draft": True, **ACCEPTED}, ("owner", "pr_draft", "B4")),
    ("a draft whose reviewer's acceptance waits for the Leader", {"draft": True, "open_accepted": ((7, True),)},
     ("owner", "pr_draft", "B4")),
    ("a draft whose bound reviewer can no longer act", {"draft": True, **UNAVAILABLE}, GONE),
    ("a draft whose bound reviewer answered and can no longer act", {"draft": True, **ACCEPTED, **UNAVAILABLE}, GONE),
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
    ("a result is an array", {"checks": [GREEN[0], {**GREEN[1], "result": ["success"]}]}, "checks_incomplete"),
    ("a result is an object", {"checks": [GREEN[0], {**GREEN[1], "result": {"a": 1}}]}, "checks_incomplete"),
    ("a row is not an object", {"checks": [GREEN[0], "success"]}, "checks_incomplete"),
    ("a check appears twice with the same result", {"checks": [*GREEN, GREEN[0]]}, "checks_incomplete"),
    ("a check has a success row and a pending row", {"checks": [GREEN[0], GREEN[1], {**GREEN[1], "result": "pending"}]}, "checks_incomplete"),
    ("the same two rows in the other order", {"checks": [GREEN[0], {**GREEN[1], "result": "pending"}, GREEN[1]]}, "checks_incomplete"),
    ("a check has a success row and a failure row", {"checks": [GREEN[0], GREEN[1], {**GREEN[1], "result": "failure"}]}, "checks_incomplete"),
    ("a row is not a required check", {"checks": [GREEN[0], {**GREEN[1], "name": "other"}]}, "checks_incomplete"),
    ("a duplicated check, one row malformed and one pending", {"checks": [GREEN[0], {**GREEN[1], "result": ["x"]}, {**GREEN[1], "result": "pending"}]},
     "checks_incomplete"),
    ("the same rows in the other order", {"checks": [GREEN[0], {**GREEN[1], "result": "pending"}, {**GREEN[1], "result": ["x"]}]},
     "checks_incomplete"),
    ("a duplicated check, one row malformed and one failed", {"checks": [GREEN[0], {**GREEN[1], "result": {"a": 1}}, {**GREEN[1], "result": "failure"}]},
     "checks_incomplete"),
    ("the same rows with the failure first", {"checks": [GREEN[0], {**GREEN[1], "result": "failure"}, {**GREEN[1], "result": None}]},
     "checks_incomplete"),
]


@pytest.mark.parametrize(("case", "changes", "code"), MISSING, ids=[case for case, _, _ in MISSING])
def test_a_fact_that_was_not_observed_is_not_a_known_result(case, changes, code):
    assert waits(**changes) == ("unknown", code, None)


def test_a_distinct_check_decides_even_when_another_check_is_ambiguous():
    ambiguous = [{**GREEN[1], "result": ["x"]}, {**GREEN[1], "result": "failure"}]
    assert waits(checks=[{**GREEN[0], "result": "pending"}, *ambiguous]) == ("ci", "checks_running", None)
    assert waits(checks=[{**GREEN[0], "result": "failure"}, *ambiguous]) == ("owner", "checks_failing", "B4")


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
    workspace = GithubWorkspace(scope_id=scope.id, path=f"/private/world-{item.id}", leased_item_id=item.id, lease_token="lease-1", leased_at=NOW)
    db.add(workspace)
    await db.flush()
    return SimpleNamespace(item=item, scope=scope, team=team, watch=watch, workspace=workspace, v1=verifiers[0], v2=verifiers[1],
                           owner_member=store.ids.members[2 * position + 1],
                           other_member=store.ids.members[2 * (1 - position) + 1])


def _review(w, verdict="accepted", *, member=None, pr=41, head=HEAD, nonce="nonce-1", status="active"):
    return GithubHeadReview(work_item_id=w.item.id, dispatch_nonce=nonce, pr_number=pr, head_sha=head, scope_revision=0,
        reviewer_member_id=member or w.v1.member.id, verdict=verdict, summary="s", evidence_url="https://github.com/x", status=status)


LEASE = github_approval_service.lease_token_hash("lease-1")


def _revise(db, store, w, *, verdict="accepted", status="consumed", settled=True, submitted=HEAD, watch_pr=None, lease=LEASE,
            number=1, rev_item=None, reviewer=None, rev_status=None, phase="implementation", rev_slot=None, workspace=None,
            negative=None, negative_status="active", review_lease=None):
    """A scope revision 1 submitted at the head and a revision review.

    A consumed review is settled and its revision completed; an active review belongs to a submitted revision.
    `negative` adds a second review of the same revision that requires changes: "head" (another head) or "digest".
    """
    async def make():
        w.item.active_scope_revision = 1
        w.watch.scope_revision = 1
        if watch_pr is not None:
            w.watch.pr_number = watch_pr
        open_review = status == "active"
        if workspace == "other":  # a real workspace that this item does not lease
            other_workspace = GithubWorkspace(scope_id=w.scope.id, path=f"/private/other-{w.item.id}", leased_item_id=None, lease_token="lease-2")
            db.add(other_workspace)
            await db.flush()
        else:
            other_workspace = None
        revision = GithubAttemptScopeRevision(work_item_id=rev_item or w.item.id, dispatch_nonce="nonce-1", revision=number,
            owner_slot_id=rev_slot or w.item.owner_slot_id, owner_member_id=w.owner_member, phase=phase, execution_target="workspace",
            summary="s", allowed_paths=[], allowed_actions=[], allowed_commands=[], prohibited_actions=[], tool_fallbacks={},
            baseline_head_sha="b" * 40, baseline_tree_sha="c" * 40, originating_escalation_reason="x",
            expected_workspace_id=other_workspace.id if other_workspace else w.workspace.id, expected_lease_token_hash=lease, max_failed_heads=1,
            status=rev_status or ("submitted" if open_review else "completed"),
            completed_at=None if open_review or rev_status else NOW, submitted_head_sha=submitted)
        db.add(revision)
        await db.flush()
        db.add(GithubRevisionReview(work_item_id=w.item.id, revision_id=revision.id, watch_id=w.watch.id, dispatch_nonce="nonce-1",
            head_sha=HEAD, reviewer_member_id=reviewer or w.v1.member.id, expected_lease_token_hash=review_lease or lease, verdict=verdict, summary="s",
            evidence_url="https://github.com/x", status=status, settled_by_member_id=7 if settled else None))
        if negative in ("reviewer", "otheritem"):  # a second review of the same revision, head and watch
            db.add(GithubRevisionReview(work_item_id=store.ids.by_status["dispatched"] if negative == "otheritem" else w.item.id,
                revision_id=revision.id, watch_id=w.watch.id, dispatch_nonce="nonce-1", head_sha=HEAD,
                reviewer_member_id=w.v2.member.id if negative == "reviewer" else w.v1.member.id, expected_lease_token_hash=lease,
                verdict="changes_required", summary="s", evidence_url="https://github.com/x", status=negative_status))
        elif negative:
            other = "b" * 40
            extra = GithubRequiredCheckWatch(work_item_id=w.item.id, dispatch_nonce="nonce-1", scope_revision=1, pr_number=41, head_sha=other,
                owner_slot_id=w.item.owner_slot_id, policy_digest="other" if negative == "digest" else w.watch.policy_digest,
                reviewer_member_id=w.v1.member.id, checks=GREEN, observed_at=NOW, changed_at=NOW)
            db.add(extra)
            await db.flush()
            db.add(GithubRevisionReview(work_item_id=w.item.id, revision_id=revision.id, watch_id=extra.id, dispatch_nonce="nonce-1",
                head_sha=other, reviewer_member_id=w.v1.member.id, expected_lease_token_hash=lease, verdict="changes_required",
                summary="s", evidence_url="https://github.com/x", status=negative_status))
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


async def _other_provider(db, store, w):
    """A policy that names another check provider, with a watch and results that match it."""
    other = {"required_checks": [{"name": name, "app_slug": "other-app"} for name, _ in REQUIRED]}
    w.item.delivery_policy = other
    w.watch.policy_digest = _digest(effective_policy(w.item, w.scope))
    w.watch.checks = [{"name": name, "app_slug": "other-app", "result": "success"} for name, _ in REQUIRED]


async def _no_leader_member(db, store, w):
    slot = AgentTeamSlot(preset_id=w.team.id, position=30, display_name="Empty Leader", role="Leader", provider="codex-cli",
                         repo_id="fixture", repo_name="shared", repo_path="/x", launch_options={})
    db.add(slot)
    await db.flush()
    w.team.leader_slot_id = slot.id


def _observation_pause(db, w):
    db.add(GithubOwnerObservationPause(work_item_id=w.item.id, wait_key=f"wait-{w.item.id}", authority_sha256="a" * 64,
                                       status="waiting", deadline=NOW + timedelta(hours=1)))


def _second_registration(db, w):
    db.add(MailTeamMember(identity_key="second", repo_id="fixture", repo_name="shared", repo_path="/x", display_name="Second",
                          participant_kind="team_slot", team_preset_id=w.team.id, team_slot_id=w.v1.slot.id, updated_at=datetime(2000, 1, 1)))


VERIFIER_1 = ("verifier", "verifier_acceptance_missing", "Verifier 1")
NOT_CURRENT = ("verifier", "verifier_acceptance_not_current", "Verifier 1")
NOT_OBSERVED = ("unknown", "checks_not_observed", None)
INCOMPLETE = ("unknown", "checks_incomplete", None)
UNSETTLED = ("leader", "revision_acceptance_unsettled", None)  # the loader does not know the Leader's name
GONE_ROW = ("leader", "reviewer_unavailable", None)
RECORDED_ROW = ("unknown", "acceptance_recorded_not_settled", None)
UNBOUND = ("leader", "revision_negative_review_reviewer_unbound", None)
UNRESOLVABLE = ("leader", "revision_negative_review_unresolvable", None)
BLOCKED = ("leader", "revision_negative_review_open", None)
OWNER_CHANGES = ("owner", "changes_requested", None)
DRAFT = {"status_note": "PR #41 is draft. The owner must mark it ready."}
OLD_DRAFT = {**DRAFT, "updated_at": NOW - timedelta(hours=1)}
PENDING_E2E = {**GREEN[1], "result": "pending"}
OPEN = {"status": "active", "settled": False}


async def _head_by_other_and_settled_bound(db, store, w):
    db.add(_review(w, member=w.v2.member.id))
    await _revise(db, store, w)


async def _head_by_other_and_open_bound(db, store, w):
    db.add(_review(w, member=w.v2.member.id))
    await _revise(db, store, w, **OPEN)


async def _settled_then_disable(db, store, w):
    await _revise(db, store, w)
    _disable(w)


# Each case changes one stored fact and states what the Work page must say. Review 236 and review 237 are cases.
STORED = [
    ("nothing else is stored: the bound verifier is missing", lambda db, store, w: None, VERIFIER_1),
    ("an active acceptance from the eligible verifier", lambda db, store, w: db.add(_review(w)), ACCEPTED_ROW),
    ("an acceptance from a verifier that is now disabled", lambda db, store, w: (db.add(_review(w)), _disable(w)), GONE_ROW),
    ("an acceptance from a member that a newer member replaced", lambda db, store, w: (db.add(_review(w)), db.add(_newer_member(w))),
     GONE_ROW),
    ("an acceptance from the owner's own member", lambda db, store, w: db.add(_review(w, member=w.owner_member)), NOT_CURRENT),
    ("an acceptance from the second verifier while the watch binds the first", lambda db, store, w: db.add(_review(w, member=w.v2.member.id)),
     VERIFIER_1),
    ("a superseded review is ignored", lambda db, store, w: db.add(_review(w, "changes_required", status="superseded")), VERIFIER_1),
    ("a review of an older head is ignored", lambda db, store, w: db.add(_review(w, "changes_required", head="b" * 40)), VERIFIER_1),
    ("changes requested at this head", lambda db, store, w: db.add(_review(w, "changes_required")), OWNER_CHANGES),
    ("changes requested for another PR are ignored", lambda db, store, w: db.add(_review(w, "changes_required", pr=99)), VERIFIER_1),
    ("changes requested in another attempt are ignored", lambda db, store, w: db.add(_review(w, "changes_required", nonce="old")), VERIFIER_1),
    # Revision reviews: settled, open, and the identity of each.
    ("a settled revision acceptance from the eligible verifier", lambda db, store, w: _revise(db, store, w), ACCEPTED_ROW),
    ("a settled acceptance from a verifier that is now disabled", _settled_then_disable, GONE_ROW),
    ("a revision review that nobody settled", lambda db, store, w: _revise(db, store, w, settled=False), VERIFIER_1),
    ("a settled acceptance for another submitted head", lambda db, store, w: _revise(db, store, w, submitted="b" * 40), VERIFIER_1),
    ("a settled acceptance whose lease differs", lambda db, store, w: _revise(db, store, w, lease="other", review_lease=LEASE), VERIFIER_1),
    ("a settled acceptance linked to another work item's revision",
     lambda db, store, w: _revise(db, store, w, rev_item=store.ids.by_status["dispatched"]), VERIFIER_1),
    ("an open acceptance of the bound verifier waits for the Leader", lambda db, store, w: _revise(db, store, w, **OPEN), UNSETTLED),
    ("an open acceptance comes before a head acceptance of the same verifier",
     lambda db, store, w: (db.add(_review(w)), _revise(db, store, w, **OPEN)), UNSETTLED),
    ("an open acceptance of the other verifier does not answer for the bound one",
     lambda db, store, w: _revise(db, store, w, reviewer=w.v2.member.id, **OPEN), VERIFIER_1),
    ("an open acceptance of a disabled bound verifier", lambda db, store, w: (_revise(db, store, w, **OPEN), _disable(w)), GONE_ROW),
    ("an open acceptance and the binding was cleared", lambda db, store, w: (_revise(db, store, w, **OPEN), _set(w.watch, reviewer_member_id=None)),
     GONE_ROW),
    ("an open acceptance and the watch binds another verifier",
     lambda db, store, w: (_revise(db, store, w, **OPEN), _set(w.watch, reviewer_member_id=w.v2.member.id)),
     ("verifier", "verifier_acceptance_missing", "Verifier 2")),
    ("an open acceptance of a superseded revision", lambda db, store, w: _revise(db, store, w, rev_status="superseded", **OPEN), VERIFIER_1),
    ("an open acceptance of a completed revision", lambda db, store, w: _revise(db, store, w, rev_status="completed", **OPEN), VERIFIER_1),
    ("an open acceptance of a diagnostic revision", lambda db, store, w: _revise(db, store, w, phase="diagnostic", **OPEN), VERIFIER_1),
    ("an open acceptance of another owner slot's revision",
     lambda db, store, w: _revise(db, store, w, rev_slot=w.v2.slot.id, **OPEN), VERIFIER_1),
    ("an open acceptance submitted at another head", lambda db, store, w: _revise(db, store, w, submitted="b" * 40, **OPEN), VERIFIER_1),
    ("an open acceptance for another workspace", lambda db, store, w: _revise(db, store, w, workspace="other", **OPEN), VERIFIER_1),
    ("an open acceptance whose lease is not the workspace's", lambda db, store, w: _revise(db, store, w, lease="other", **OPEN), VERIFIER_1),
    ("an open acceptance of another work item's revision",
     lambda db, store, w: _revise(db, store, w, rev_item=store.ids.by_status["dispatched"], **OPEN), VERIFIER_1),
    ("an open acceptance of another revision", lambda db, store, w: _revise(db, store, w, number=2, **OPEN), VERIFIER_1),
    ("a head accepted by the other verifier and the bound one settled", _head_by_other_and_settled_bound, ACCEPTED_ROW),
    ("a head accepted by the other verifier and the bound one still open", _head_by_other_and_open_bound, UNSETTLED),
    ("an open acceptance and an incompatible negative review of another head",
     lambda db, store, w: _revise(db, store, w, negative="head", **OPEN), ("leader", "revision_negative_review_open", None)),
    ("an open acceptance and an incompatible negative review of another policy digest",
     lambda db, store, w: _revise(db, store, w, negative="digest", **OPEN), ("leader", "revision_negative_review_open", None)),
    ("an incompatible negative review that was withdrawn does not block",
     lambda db, store, w: _revise(db, store, w, negative="head", negative_status="withdrawn", **OPEN), UNSETTLED),
    ("an incompatible negative review that was consumed does not block",
     lambda db, store, w: _revise(db, store, w, negative="head", negative_status="consumed", **OPEN), UNSETTLED),
    # Review 239: who can dispose of a negative review, and what the settlement service sees and requires.
    ("a negative review of the bound reviewer is the owner's to correct", lambda db, store, w: _revise(db, store, w, verdict="changes_required", **OPEN),
     OWNER_CHANGES),
    ("a negative review of a reviewer that the watch no longer binds", lambda db, store, w: (
        _revise(db, store, w, verdict="changes_required", **OPEN), _set(w.watch, reviewer_member_id=w.v2.member.id)), UNBOUND),
    ("a negative review of a bound reviewer whose slot was disabled", lambda db, store, w: (
        _revise(db, store, w, verdict="changes_required", **OPEN), _disable(w)), UNRESOLVABLE),
    ("a negative review of a reviewer that a newer member replaced", lambda db, store, w: (
        _revise(db, store, w, verdict="changes_required", **OPEN), db.add(_newer_member(w))), UNRESOLVABLE),
    ("a negative review of another reviewer on the same head and watch", lambda db, store, w: _revise(db, store, w,
     verdict="changes_required", reviewer=w.v2.member.id, **OPEN), UNBOUND),
    ("a valid acceptance and a negative review of another reviewer on the same head and watch",
     lambda db, store, w: _revise(db, store, w, negative="reviewer", **OPEN), BLOCKED),
    ("a valid acceptance and a negative review whose own work item is another item", lambda db, store, w: _revise(db, store, w,
     negative="otheritem", **OPEN), BLOCKED),
    ("a negative review of another work item's revision does not block", lambda db, store, w: _revise(db, store, w, negative="otheritem",
     rev_item=store.ids.by_status["dispatched"], **OPEN), VERIFIER_1),
    ("two registered members on the reviewer's slot", lambda db, store, w: (_revise(db, store, w, **OPEN), _second_registration(db, w)), GONE_ROW),
    ("a leased workspace that is disabled", lambda db, store, w: (_revise(db, store, w, **OPEN), _set(w.workspace, enabled=False)), RECORDED_ROW),
    ("a policy that names another check provider", lambda db, store, w: (_revise(db, store, w, **OPEN), _other_provider(db, store, w)), RECORDED_ROW),
    ("a team Leader slot without a registered member", lambda db, store, w: (_revise(db, store, w, **OPEN), _no_leader_member(db, store, w)),
     RECORDED_ROW),
    ("an owner observation that is waiting", lambda db, store, w: (_revise(db, store, w, **OPEN), _observation_pause(db, w)), RECORDED_ROW),
    ("a head acceptance of the bound reviewer and a disabled workspace", lambda db, store, w: (db.add(_review(w)), _revise(db, store, w, **OPEN),
     _set(w.workspace, enabled=False)), ACCEPTED_ROW),
    ("an incompatible negative review of a completed revision is not an owner action", lambda db, store, w: _revise(db, store, w, negative="head",
     verdict="accepted", status="consumed", settled=False), VERIFIER_1),
    ("an open revision review that requires changes", lambda db, store, w: _revise(db, store, w, verdict="changes_required", **OPEN),
     OWNER_CHANGES),
    ("an open negative review of a superseded revision", lambda db, store, w: _revise(db, store, w, verdict="changes_required",
     rev_status="superseded", **OPEN), VERIFIER_1),
    ("an open negative review of another submitted head", lambda db, store, w: _revise(db, store, w, verdict="changes_required",
     submitted="b" * 40, **OPEN), UNBOUND),
    ("an open negative review of another revision", lambda db, store, w: _revise(db, store, w, verdict="changes_required",
     number=2, **OPEN), VERIFIER_1),
    ("an open negative review linked to another work item's revision", lambda db, store, w: _revise(db, store, w,
     verdict="changes_required", rev_item=store.ids.by_status["dispatched"], **OPEN), VERIFIER_1),
    ("an open negative review whose watch is for another policy", lambda db, store, w: (_revise(db, store, w, verdict="changes_required", **OPEN),
     _set(w.watch, policy_digest="other")), UNBOUND),
    # The watch and the check matrix.
    ("a watch for another PR", lambda db, store, w: _set(w.watch, pr_number=99), NOT_OBSERVED),
    ("a watch for another owner slot", lambda db, store, w: _set(w.watch, owner_slot_id=w.item.owner_slot_id + 99), NOT_OBSERVED),
    ("a watch built for another policy", lambda db, store, w: _set(w.watch, policy_digest="other"), NOT_OBSERVED),
    ("a watch for an older head is ignored", lambda db, store, w: _set(w.watch, head_sha="b" * 40), NOT_OBSERVED),
    ("a watch whose checks are not a list", lambda db, store, w: _set(w.watch, checks={"backend": "success"}), NOT_OBSERVED),
    ("a green observation, then an unreadable read of this head",
     lambda db, store, w: _set(w.item, checks_unavailable_since=NOW, checks_unavailable_reason="api_error", checks_unavailable_head_sha=HEAD),
     ("unknown", "checks_unreadable", None)),
    ("an unreadable marker of an older head is ignored",
     lambda db, store, w: _set(w.item, checks_unavailable_since=NOW, checks_unavailable_reason="api_error", checks_unavailable_head_sha="b" * 40),
     VERIFIER_1),
    ("a success next to a malformed row", lambda db, store, w: _set(w.watch, checks=[GREEN[0], {"name": "e2e"}]), INCOMPLETE),
    ("a result that is an array", lambda db, store, w: _set(w.watch, checks=[GREEN[0], {**GREEN[1], "result": ["success"]}]), INCOMPLETE),
    ("a pending and a success row for one check", lambda db, store, w: _set(w.watch, checks=[*GREEN, PENDING_E2E]), INCOMPLETE),
    ("the same two rows in the other order", lambda db, store, w: _set(w.watch, checks=[GREEN[0], PENDING_E2E, GREEN[1]]), INCOMPLETE),
    ("a duplicated check with a malformed row and a pending row", lambda db, store, w: _set(w.watch,
     checks=[GREEN[0], {**GREEN[1], "result": ["x"]}, PENDING_E2E]), INCOMPLETE),
    ("a duplicated check with a malformed row and a failed row", lambda db, store, w: _set(w.watch,
     checks=[GREEN[0], {**GREEN[1], "result": "failure"}, {**GREEN[1], "result": {"a": 1}}]), INCOMPLETE),
    ("a distinct failed check next to an ambiguous one", lambda db, store, w: _set(w.watch,
     checks=[{**GREEN[0], "result": "failure"}, GREEN[1], PENDING_E2E]), ("owner", "checks_failing", None)),
    # Known owner actions and drafts.
    ("changes requested while the observation is out of date",
     lambda db, store, w: (db.add(_review(w, "changes_required")), _set(w.watch, observed_at=NOW - timedelta(hours=1))), OWNER_CHANGES),
    ("a draft, no reviewer asked, one check without a result",
     lambda db, store, w: (_set(w.item, **DRAFT), _set(w.watch, reviewer_member_id=None, checks=[GREEN[0], {**GREEN[1], "result": "unknown"}])),
     ("owner", "pr_draft", None)),
    ("a draft while the bound reviewer is still asked", lambda db, store, w: _set(w.item, **DRAFT), VERIFIER_1),
    ("a draft after the bound reviewer answered", lambda db, store, w: (_set(w.item, **DRAFT), db.add(_review(w))), ("owner", "pr_draft", None)),
    ("a draft after the bound reviewer's acceptance was recorded", lambda db, store, w: (_set(w.item, **DRAFT), _revise(db, store, w, **OPEN)),
     ("owner", "pr_draft", None)),
    ("a draft whose accepting reviewer was disabled", lambda db, store, w: (_set(w.item, **DRAFT), db.add(_review(w)), _disable(w)), GONE_ROW),
    ("a draft whose bound reviewer was disabled before any answer", lambda db, store, w: (_set(w.item, **DRAFT), _disable(w)), GONE_ROW),
    ("a draft note that is an hour old is not a draft",
     lambda db, store, w: (_set(w.item, **OLD_DRAFT), _set(w.watch, reviewer_member_id=None)), ("verifier", "verifier_acceptance_missing", None)),
    ("a draft note for another PR is not a draft",
     lambda db, store, w: (_set(w.item, status_note="PR #99 is draft. The owner must mark it ready."), _set(w.watch, reviewer_member_id=None)),
     ("verifier", "verifier_acceptance_missing", None)),
    ("a bound member of the other team cannot act", lambda db, store, w: _set(w.watch, reviewer_member_id=w.other_member), GONE_ROW),
]


def _steps(outcome):
    """A case returns one step or a tuple of steps; a step is a value or an awaitable that still has to run."""
    return outcome if isinstance(outcome, tuple) else (outcome,)


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "change", "expected"), STORED, ids=[case for case, _, _ in STORED])
async def test_the_loader_applies_the_gates_to_the_stored_facts(factory_store, case, change, expected):
    async with factory_store.maker() as db:
        world = await _world(factory_store, db)
        for outcome in _steps(change(db, factory_store, world)):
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
@pytest.mark.parametrize("checks", [
    [GREEN[0], {**GREEN[1], "result": ["success"]}], {"backend": "success"}, "success", [GREEN[0], {"name": ["e2e"], "app_slug": 1, "result": None}],
], ids=["a result that is an array", "checks that are an object", "checks that are a string", "a row with values of the wrong types"])
async def test_malformed_stored_checks_never_make_the_work_item_unavailable(factory_client, factory_store, checks):
    async with factory_store.maker() as db:
        world = await _world(factory_store, db)
        world.item.updated_at = NOW
        world.watch.observed_at = projection.utc_now().replace(tzinfo=None)
        world.watch.checks = checks
        await db.commit()
        item_id = world.item.id
    for path in (f"/api/v1/factory/work-items/{item_id}", "/api/v1/factory/work-items?category=active"):
        response = await factory_client.get(path)
        assert response.status_code == 200, (path, response.text)
    waiting = (await factory_client.get(f"/api/v1/factory/work-items/{item_id}")).json()["work_item"]["waiting"]
    assert waiting["actor"] == "unknown" and waiting["reason_code"] in {"checks_incomplete", "checks_not_observed"}


@pytest.mark.asyncio
async def test_a_changed_team_leader_is_the_name_of_a_leader_action(factory_client, factory_store):
    async with factory_store.maker() as db:
        world = await _world(factory_store, db)
        world.item.updated_at = NOW
        world.watch.observed_at = projection.utc_now().replace(tzinfo=None)
        former = AgentTeamSlot(preset_id=world.team.id, position=20, display_name="Former Leader", role="Leader", provider="codex-cli",
                               repo_id="fixture", repo_name="shared", repo_path="/x", launch_options={})
        db.add(former)
        await db.flush()
        member = MailTeamMember(identity_key=f"former-{former.id}", repo_id="fixture", repo_name="shared", repo_path="/x",
            display_name="Former Leader", participant_kind="team_slot", team_preset_id=world.team.id, team_slot_id=former.id)
        db.add(member)
        await db.flush()
        world.item.ack_approver_member_id = member.id  # the Leader who approved the plan is no longer the team's Leader
        _disable(world)  # the assigned verifier can no longer act, so the Leader must assign another
        await db.commit()
        item_id, former_slot = world.item.id, former.id
        leader_slot = world.team.leader_slot_id
    body = (await factory_client.get(f"/api/v1/factory/work-items/{item_id}")).json()["work_item"]
    assert (body["waiting"]["actor"], body["waiting"]["reason_code"]) == ("leader", "reviewer_unavailable")
    assert body["waiting"]["name"] == "Leader" and body["approver"]["slot_id"] == former_slot != leader_slot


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
        assert counts[0] == counts[1] <= 8
