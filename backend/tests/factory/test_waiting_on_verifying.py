"""#2140: a verifying item names who it waits on, from facts the factory stored at the current head.

A fact that was not observed, was read for another PR, or cannot be trusted is never read as a known result. The
loader applies the same rules as the acceptance gate and the check watch (V1 reviews 236 to 241 on the first attempt).
The wait state does not infer a missing security review from the recorded facts.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, GithubAttemptScopeRevision, GithubHeadReview, GithubRequiredCheckWatch,
    GithubRevisionReview, GithubWorkItem, GithubWorkspace, MailTeamMember, TeamGithubScope,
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
    """Green checks, no review row and a current reviewer named on the watch: the verifier is missing."""
    base = VerifyingFacts(head=HEAD, checks=tuple(GREEN), required=REQUIRED, observed_at=NOW - timedelta(seconds=30),
                          unreadable=False, review="none", draft=False, verifier_name="V1", owner_name="B4")
    return replace(base, **changes)


def with_check(result):
    return [GREEN[0], {**GREEN[1], "result": result}]


def waits(**changes):
    result = explain_verifying(facts(**changes), NOW)
    return result.actor, result.reason_code, result.name


# Each case differs from the base facts in one deciding fact. The order is the issue's order.
BRANCHES = [
    ("a required check is running", {"checks": with_check("pending")}, ("ci", "checks_running", None)),
    ("a required check failed", {"checks": with_check("failure")}, ("owner", "checks_failing", "B4")),
    ("the latest head review requires changes", {"review": "negative"}, ("owner", "changes_requested", "B4")),
    ("green checks and changes requested: the #2125 shape is the owner, not checks", {"review": "negative"},
     ("owner", "changes_requested", "B4")),
    ("the PR is a draft and no review row exists", {"draft": True}, ("owner", "pr_draft", "B4")),
    ("a draft, and the matrix is incomplete", {"draft": True, "checks": GREEN[:1]}, ("owner", "pr_draft", "B4")),
    ("a draft, but an acceptance is recorded", {"draft": True, "review": "accepted"}, ("unknown", "acceptance_recorded", None)),
    ("checks are green and no one accepted", {}, ("verifier", "verifier_acceptance_missing", "V1")),
    ("checks are green, no one accepted, and no reviewer is bound", {"verifier_name": None},
     ("verifier", "verifier_acceptance_missing", None)),
    ("the acceptance is not from a current verifier", {"review": "not_current"}, ("verifier", "verifier_acceptance_not_current", "V1")),
    ("the head changed after an acceptance", {"review": "earlier_head"}, ("verifier", "head_changed_since_acceptance", "V1")),
    ("an acceptance of a current verifier is recorded", {"review": "accepted"}, ("unknown", "acceptance_recorded", None)),
    ("a revision acceptance waits for settlement", {"review": "unsettled"}, ("unknown", "revision_acceptance_unsettled", None)),
    ("the review records conflict or do not match", {"review": "unclear"}, ("unknown", "review_state_unclear", None)),
    # The order of the issue: a running check, then an owner action, then the reviews.
    ("a running check comes before changes requested", {"checks": with_check("pending"), "review": "negative"}, ("ci", "checks_running", None)),
    ("a running check comes before unclear reviews", {"checks": with_check("pending"), "review": "unclear"}, ("ci", "checks_running", None)),
    ("a failed check and changes requested are both the owner's", {"checks": with_check("failure"), "review": "negative"},
     ("owner", "checks_failing", "B4")),
    ("changes requested while the observation is out of date", {"review": "negative", "observed_at": NOW - timedelta(hours=1)},
     ("owner", "changes_requested", "B4")),
    ("unclear reviews come before a draft", {"review": "unclear", "draft": True}, ("unknown", "review_state_unclear", None)),
    ("a draft with a stale review still asks the verifier after green checks", {"draft": True, "review": "not_current"},
     ("verifier", "verifier_acceptance_not_current", "V1")),
    ("an acceptance is never inferred from green checks: unobserved checks give no actor", {"checks": None},
     ("unknown", "checks_not_observed", None)),
    ("an acceptance with checks not observed shows the missing check evidence", {"review": "accepted", "checks": None},
     ("unknown", "checks_not_observed", None)),
    ("the security case: one accepted row cannot show a missing second acceptance", {"review": "accepted", "verifier_name": "V1"},
     ("unknown", "acceptance_recorded", None)),
]


@pytest.mark.parametrize(("case", "changes", "expected"), BRANCHES, ids=[case for case, _, _ in BRANCHES])
def test_each_branch_names_its_actor(case, changes, expected):
    assert waits(**changes) == expected


def test_no_facts_or_no_head_names_no_actor():
    assert explain_verifying(None, NOW).reason_code == "no_head_recorded"
    assert waits(head=None) == ("unknown", "no_head_recorded", None)
    assert waits(head=None, draft=True) == ("owner", "pr_draft", "B4")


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
    ("a complete green matrix and a row that is not an object", {"checks": [*GREEN, "success"]}, "checks_incomplete"),
    ("a complete green matrix and a row that names no required check",
     {"checks": [*GREEN, {"name": "other", "app_slug": "x", "result": "success"}]}, "checks_incomplete"),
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


def _review(w, verdict="accepted", *, member=None, pr=41, head=HEAD, nonce="nonce-1", status="active", kind="general"):
    return GithubHeadReview(work_item_id=w.item.id, dispatch_nonce=nonce, pr_number=pr, head_sha=head, scope_revision=0,
        reviewer_member_id=member or w.v1.member.id, verdict=verdict, summary="s", evidence_url="https://github.com/x",
        status=status, review_kind=kind)


LEASE = github_approval_service.lease_token_hash("lease-1")


def _revise(db, store, w, *, verdict="accepted", status="consumed", settled=True, submitted=HEAD, watch_pr=None, lease=LEASE,
            number=1, rev_item=None, reviewer=None, rev_status=None, phase="implementation", rev_slot=None, workspace=None,
            negative=None, negative_status="active", review_lease=None, review_item=None):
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
        db.add(GithubRevisionReview(work_item_id=review_item or w.item.id, revision_id=revision.id, watch_id=w.watch.id, dispatch_nonce="nonce-1",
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




V1R = ("verifier", "verifier_acceptance_missing", "Verifier 1")
V1R_UNNAMED = ("verifier", "verifier_acceptance_missing", None)
NOT_CURRENT = ("verifier", "verifier_acceptance_not_current", "Verifier 1")
NOT_CURRENT_UNNAMED = ("verifier", "verifier_acceptance_not_current", None)
EARLIER = ("verifier", "head_changed_since_acceptance", "Verifier 1")
RECORDED = ("unknown", "acceptance_recorded", None)
UNSETTLED = ("unknown", "revision_acceptance_unsettled", None)
UNCLEAR = ("unknown", "review_state_unclear", None)
CHANGES = ("owner", "changes_requested", None)
# #2153: the Leader can restore the assignment, or an eligible replacement can supersede the review.
REASSIGNED = ("leader", "negative_review_reviewer_changed", None)
REPLACEABLE = ("leader", "negative_review_replacement_available", None)
NOT_OBSERVED = ("unknown", "checks_not_observed", None)
INCOMPLETE = ("unknown", "checks_incomplete", None)
DRAFT = {"status_note": "PR #41 is draft. The owner must mark it ready."}
OPEN = {"status": "active", "settled": False}
NEGATIVE = {"verdict": "changes_required", **OPEN}
PENDING_E2E = {**GREEN[1], "result": "pending"}


async def _owner_has_verifier_role(db, store, w):
    (await db.get(AgentTeamSlot, w.item.owner_slot_id)).role = "Verifier"


async def _builder_accepts(db, store, w):
    """An enabled, current member of this team whose slot is not a verifier slot records an acceptance."""
    slot = AgentTeamSlot(preset_id=w.team.id, position=40, display_name="Builder 9", role="Builder", provider="codex-cli",
                         repo_id="fixture", repo_name="shared", repo_path="/x", launch_options={})
    db.add(slot)
    await db.flush()
    member = MailTeamMember(identity_key=f"builder-{slot.id}", repo_id="fixture", repo_name="shared", repo_path="/x",
                            display_name="Builder 9", participant_kind="team_slot", team_preset_id=w.team.id, team_slot_id=slot.id)
    db.add(member)
    await db.flush()
    db.add(_review(w, member=member.id))


async def _v2_then_v1(db, store, w):
    """V2 accepted, then V1 accepted: the factory keeps one active row, so the earlier one is superseded."""
    db.add(_review(w, member=w.v2.member.id, status="superseded"))
    db.add(_review(w))


# Each case changes one stored fact and states what the Work page must say. The reviews 236 to 241 are cases.
STORED = [
    ("nothing else is stored: the bound verifier is missing", lambda db, store, w: None, V1R),
    ("a bound member of the other team cannot be named", lambda db, store, w: _set(w.watch, reviewer_member_id=w.other_member), V1R_UNNAMED),
    # Head reviews: the latest active row at this head decides, as the acceptance gate does.
    ("an active acceptance of an eligible verifier", lambda db, store, w: db.add(_review(w)), RECORDED),
    ("an acceptance of the second verifier while the watch binds the first", lambda db, store, w: db.add(_review(w, member=w.v2.member.id)), RECORDED),
    ("V2 accepted and V1 accepted later: one active row, the same answer", _v2_then_v1, RECORDED),
    ("V2 accepted and V1 has no row: the factory cannot tell a missing second acceptance", lambda db, store, w: db.add(_review(w, member=w.v2.member.id)),
     RECORDED),
    ("an acceptance of a verifier that is now disabled", lambda db, store, w: (db.add(_review(w)), _disable(w)), NOT_CURRENT_UNNAMED),
    ("an acceptance of a member that a newer member replaced", lambda db, store, w: (db.add(_review(w)), db.add(_newer_member(w))),
     NOT_CURRENT_UNNAMED),
    ("an acceptance of the owner's own member", lambda db, store, w: db.add(_review(w, member=w.owner_member)), NOT_CURRENT),
    ("an acceptance of the owner's own member is not current even when the owner's slot has the verifier role",
     lambda db, store, w: (_owner_has_verifier_role(db, store, w), db.add(_review(w, member=w.owner_member))), NOT_CURRENT),
    ("an acceptance of a member whose slot is not a verifier slot is not current", _builder_accepts, NOT_CURRENT),
    ("an acceptance of an earlier head only", lambda db, store, w: db.add(_review(w, head="b" * 40)), EARLIER),
    ("a superseded review is ignored", lambda db, store, w: db.add(_review(w, "changes_required", status="superseded")), V1R),
    ("a negative review of an older head is ignored", lambda db, store, w: db.add(_review(w, "changes_required", head="b" * 40)), V1R),
    ("a negative review for another PR is ignored", lambda db, store, w: db.add(_review(w, "changes_required", pr=99)), V1R),
    ("a negative review in another attempt is ignored", lambda db, store, w: db.add(_review(w, "changes_required", nonce="old")), V1R),
    ("a negative review of an eligible verifier is the owner's to correct", lambda db, store, w: db.add(_review(w, "changes_required")), CHANGES),
    ("a negative review of a verifier that is now disabled does not name the owner",
     lambda db, store, w: (db.add(_review(w, "changes_required")), _disable(w)), UNCLEAR),
    ("a negative review of a member that a newer member replaced does not name the owner",
     lambda db, store, w: (db.add(_review(w, "changes_required")), db.add(_newer_member(w))), UNCLEAR),
    ("a negative review of the owner's own member does not name the owner",
     lambda db, store, w: db.add(_review(w, "changes_required", member=w.owner_member)), UNCLEAR),
    # Revision reviews (scope revision 1): settled, open, negative, and the match of each row.
    ("a settled revision acceptance", lambda db, store, w: _revise(db, store, w), RECORDED),
    # V1 review 1213: a settled current review is not conflicting history, and it must still be from an eligible verifier.
    ("a settled current acceptance and an acceptance of an earlier head: the earlier row is history",
     lambda db, store, w: (db.add(_review(w, head="b" * 40)), _revise(db, store, w)), RECORDED),
    ("a settled current acceptance of a verifier that is now disabled is no longer current",
     lambda db, store, w: (_revise(db, store, w), _disable(w)), NOT_CURRENT_UNNAMED),
    ("a settled current acceptance of a member that a newer member replaced is no longer current",
     lambda db, store, w: (_revise(db, store, w), db.add(_newer_member(w))), NOT_CURRENT_UNNAMED),
    ("a settled acceptance of a disabled verifier names the bound verifier when that one is eligible",
     lambda db, store, w: (_revise(db, store, w, reviewer=w.v2.member.id), _set(w.v2.slot, enabled=False)), NOT_CURRENT),
    ("an earlier-head acceptance and a stale settled acceptance read as not current",
     lambda db, store, w: (db.add(_review(w, head="b" * 40)), _revise(db, store, w), _disable(w)), NOT_CURRENT_UNNAMED),
    ("a head acceptance of an eligible verifier decides over a stale settled acceptance",
     lambda db, store, w: (db.add(_review(w)), _revise(db, store, w, reviewer=w.v2.member.id), _set(w.v2.slot, enabled=False)), RECORDED),
    ("a stale head acceptance decides over an eligible settled acceptance",
     lambda db, store, w: (db.add(_review(w, member=w.v2.member.id)), _revise(db, store, w), _set(w.v2.slot, enabled=False)), NOT_CURRENT),
    ("a negative head review decides over a settled acceptance", lambda db, store, w: (db.add(_review(w, "changes_required")), _revise(db, store, w)),
     CHANGES),
    ("an open acceptance and an earlier-head acceptance: the earlier row is history",
     lambda db, store, w: (db.add(_review(w, head="b" * 40)), _revise(db, store, w, **OPEN)), UNSETTLED),
    ("a settled acceptance of a revision linked to another work item is ignored",
     lambda db, store, w: _revise(db, store, w, rev_item=store.ids.by_status["dispatched"]), V1R),
    ("a consumed acceptance that nobody settled is unclear", lambda db, store, w: _revise(db, store, w, settled=False), UNCLEAR),
    ("a settled acceptance of another submitted head is unclear", lambda db, store, w: _revise(db, store, w, submitted="b" * 40), UNCLEAR),
    ("a settled acceptance whose lease differs from its revision is unclear",
     lambda db, store, w: _revise(db, store, w, lease="other", review_lease=LEASE), UNCLEAR),
    ("an open acceptance waits for settlement, and no Leader is named", lambda db, store, w: _revise(db, store, w, **OPEN), UNSETTLED),
    ("an open acceptance is not mistaken for a missing verifier, even with green checks",
     lambda db, store, w: _revise(db, store, w, **OPEN), UNSETTLED),
    ("an open acceptance and a head acceptance of the same verifier", lambda db, store, w: (db.add(_review(w)), _revise(db, store, w, **OPEN)),
     UNSETTLED),
    ("an open acceptance of the other verifier", lambda db, store, w: _revise(db, store, w, reviewer=w.v2.member.id, **OPEN), UNSETTLED),
    ("an open acceptance after the verifier was disabled still says it is unsettled", lambda db, store, w: (_revise(db, store, w, **OPEN), _disable(w)),
     UNSETTLED),
    ("an open acceptance of a superseded revision is unclear", lambda db, store, w: _revise(db, store, w, rev_status="superseded", **OPEN), UNCLEAR),
    ("an open acceptance of a diagnostic revision is unclear", lambda db, store, w: _revise(db, store, w, phase="diagnostic", **OPEN), UNCLEAR),
    ("an open acceptance of another owner slot's revision is unclear",
     lambda db, store, w: _revise(db, store, w, rev_slot=w.v2.slot.id, **OPEN), UNCLEAR),
    ("an open acceptance submitted at another head is unclear", lambda db, store, w: _revise(db, store, w, submitted="b" * 40, **OPEN), UNCLEAR),
    ("an open acceptance whose lease differs is unclear", lambda db, store, w: _revise(db, store, w, lease="other", review_lease=LEASE, **OPEN), UNCLEAR),
    ("an open acceptance of another work item's revision is ignored",
     lambda db, store, w: _revise(db, store, w, rev_item=store.ids.by_status["dispatched"], **OPEN), V1R),
    ("an open acceptance of another revision is ignored", lambda db, store, w: _revise(db, store, w, number=2, **OPEN), V1R),
    ("an open acceptance and an open negative review of another reviewer conflict",
     lambda db, store, w: _revise(db, store, w, negative="reviewer", **OPEN), UNCLEAR),
    ("an acceptance row of another work item attached to this revision is unclear",
     lambda db, store, w: _revise(db, store, w, review_item=store.ids.by_status["dispatched"], **OPEN), UNCLEAR),
    ("a review row of another work item attached to this revision is unclear",
     lambda db, store, w: _revise(db, store, w, negative="otheritem", **OPEN), UNCLEAR),
    ("a negative review of the bound reviewer is the owner's to correct", lambda db, store, w: _revise(db, store, w, **NEGATIVE), CHANGES),
    ("a negative review of a reviewer that the watch no longer binds does not name the owner",
     lambda db, store, w: (_revise(db, store, w, **NEGATIVE), _set(w.watch, reviewer_member_id=w.v2.member.id)), REASSIGNED),
    ("a negative review of the bound reviewer who was disabled does not name the owner",
     lambda db, store, w: (_revise(db, store, w, **NEGATIVE), _disable(w)), REPLACEABLE),
    ("a negative review by another reviewer than the bound one does not name the owner",
     lambda db, store, w: _revise(db, store, w, reviewer=w.v2.member.id, **NEGATIVE), REASSIGNED),
    ("a negative review of a superseded revision is unclear", lambda db, store, w: _revise(db, store, w, rev_status="superseded", **NEGATIVE), UNCLEAR),
    ("a negative review of another work item's revision is ignored",
     lambda db, store, w: _revise(db, store, w, rev_item=store.ids.by_status["dispatched"], **NEGATIVE), V1R),
    ("a revision negative and a head acceptance conflict", lambda db, store, w: (db.add(_review(w)), _revise(db, store, w, **NEGATIVE)), UNCLEAR),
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
     V1R),
    ("a success next to a malformed row", lambda db, store, w: _set(w.watch, checks=[GREEN[0], {"name": "e2e"}]), INCOMPLETE),
    ("a result that is an array", lambda db, store, w: _set(w.watch, checks=[GREEN[0], {**GREEN[1], "result": ["success"]}]), INCOMPLETE),
    ("a pending and a success row for one check", lambda db, store, w: _set(w.watch, checks=[*GREEN, PENDING_E2E]), INCOMPLETE),
    ("the same two rows in the other order", lambda db, store, w: _set(w.watch, checks=[GREEN[0], PENDING_E2E, GREEN[1]]), INCOMPLETE),
    ("a duplicated check with a malformed row and a pending row",
     lambda db, store, w: _set(w.watch, checks=[GREEN[0], {**GREEN[1], "result": ["x"]}, PENDING_E2E]), INCOMPLETE),
    ("a duplicated check with a malformed row and a failed row",
     lambda db, store, w: _set(w.watch, checks=[GREEN[0], {**GREEN[1], "result": "failure"}, {**GREEN[1], "result": {"a": 1}}]), INCOMPLETE),
    ("a distinct failed check next to an ambiguous one",
     lambda db, store, w: _set(w.watch, checks=[{**GREEN[0], "result": "failure"}, GREEN[1], PENDING_E2E]), ("owner", "checks_failing", None)),
    ("a running check", lambda db, store, w: _set(w.watch, checks=[GREEN[0], PENDING_E2E]), ("ci", "checks_running", None)),
    ("an acceptance with an old observation shows the check evidence",
     lambda db, store, w: (db.add(_review(w)), _set(w.watch, observed_at=NOW - timedelta(hours=1))), ("unknown", "checks_observation_stale", None)),
    # Known owner actions and drafts.
    ("changes requested while the observation is out of date",
     lambda db, store, w: (db.add(_review(w, "changes_required")), _set(w.watch, observed_at=NOW - timedelta(hours=1))), CHANGES),
    ("a draft and no review row", lambda db, store, w: _set(w.item, **DRAFT), ("owner", "pr_draft", None)),
    ("a draft and one check without a result",
     lambda db, store, w: (_set(w.item, **DRAFT), _set(w.watch, checks=[GREEN[0], {**GREEN[1], "result": "unknown"}])), ("owner", "pr_draft", None)),
    ("a draft after a recorded acceptance is not the owner's step", lambda db, store, w: (_set(w.item, **DRAFT), db.add(_review(w))), RECORDED),
    ("a draft with an open revision acceptance is not the owner's step",
     lambda db, store, w: (_set(w.item, **DRAFT), _revise(db, store, w, **OPEN)), UNSETTLED),
    ("a draft with changes requested is the owner's step for the review", lambda db, store, w: (_set(w.item, **DRAFT), db.add(_review(w, "changes_required"))),
     CHANGES),
    ("a draft note that is an hour old is not a draft", lambda db, store, w: _set(w.item, **DRAFT, updated_at=NOW - timedelta(hours=1)), V1R),
    ("a draft note for another PR is not a draft",
     lambda db, store, w: _set(w.item, status_note="PR #99 is draft. The owner must mark it ready."), V1R),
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
    assert waiting["name"] and waiting["reason_code"] != "checks_running"


@pytest.mark.asyncio
async def test_the_work_page_names_the_bound_verifier(factory_client, factory_store):
    async with factory_store.maker() as db:
        world = await _world(factory_store, db)
        world.watch.observed_at = projection.utc_now().replace(tzinfo=None)
        await db.commit()
        item_id = world.item.id
    waiting = (await factory_client.get(f"/api/v1/factory/work-items/{item_id}")).json()["work_item"]["waiting"]
    assert (waiting["actor"], waiting["reason_code"], waiting["name"]) == ("verifier", "verifier_acceptance_missing", "Verifier 1")


@pytest.mark.asyncio
@pytest.mark.parametrize("with_security", [False, True])
async def test_work_views_list_only_the_active_review_facts_of_the_current_head(factory_client, factory_store, with_security):
    async with factory_store.maker() as db:
        world = await _world(factory_store, db)
        world.watch.observed_at = projection.utc_now().replace(tzinfo=None)
        reviewer = world.v2.member.id
        db.add_all([
            _review(world),
            _review(world, member=reviewer, kind="security", status="superseded"),
            _review(world, member=reviewer, kind="security", pr=44),
            _review(world, member=reviewer, kind="security", nonce="older-attempt"),
            _review(world, member=reviewer, kind="security", head="b" * 40),
        ])
        expected = [{"review_kind": "general", "reviewer_member_id": world.v1.member.id,
                     "reviewer_name": "Verifier 1", "verdict": "accepted"}]
        if with_security:
            db.add(_review(world, member=reviewer, kind="security"))
            expected.append({"review_kind": "security", "reviewer_member_id": reviewer,
                             "reviewer_name": "Verifier 2", "verdict": "accepted"})
        item_id, number = world.item.id, world.item.issue_number
        await db.commit()
    detail = await factory_client.get(f"/api/v1/factory/work-items/{item_id}")
    listing = await factory_client.get(f"/api/v1/factory/work-items?issue_number={number}")
    assert detail.status_code == listing.status_code == 200
    work = detail.json()["work_item"]
    row = next(projection for projection in listing.json()["items"] if projection["item"]["id"] == item_id)
    assert work["review_facts"] == row["review_facts"] == expected
    assert work["waiting"]["reason_code"] == "acceptance_recorded"


@pytest.mark.asyncio
@pytest.mark.parametrize("security_last", [True, False], ids=["security-last", "general-last"])
async def test_work_waiting_uses_the_latest_verdict_across_review_kinds(factory_client, factory_store, security_last):
    async with factory_store.maker() as db:
        world = await _world(factory_store, db)
        world.watch.observed_at = projection.utc_now().replace(tzinfo=None)
        general = _review(world)
        security = _review(world, "changes_required", member=world.v2.member.id, kind="security")
        db.add_all((general, security) if security_last else (security, general))
        item_id = world.item.id
        await db.commit()

    response = await factory_client.get(f"/api/v1/factory/work-items/{item_id}")
    assert response.status_code == 200
    work = response.json()["work_item"]
    assert len(work["review_facts"]) == 2
    assert {fact["review_kind"] for fact in work["review_facts"]} == {"general", "security"}
    expected = ("owner", "changes_requested") if security_last else ("unknown", "acceptance_recorded")
    assert (work["waiting"]["actor"], work["waiting"]["reason_code"]) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("checks", [
    [GREEN[0], {**GREEN[1], "result": ["success"]}], {"backend": "success"}, "success", [GREEN[0], {"name": ["e2e"], "app_slug": 1, "result": None}],
], ids=["a result that is an array", "checks that are an object", "checks that are a string", "a row with values of the wrong types"])
async def test_malformed_stored_checks_never_make_the_work_item_unavailable(factory_client, factory_store, checks):
    async with factory_store.maker() as db:
        world = await _world(factory_store, db)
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
        assert counts[0] == counts[1] <= 5
