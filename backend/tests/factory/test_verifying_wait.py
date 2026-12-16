"""#2153: Work names a recovery action for a blocked revision review only when that action is available.

The withdrawal route needs the review's own author bound to the current-head, current-policy watch
(github_terminal_revision_service._review_context). A review recorded by the watch's current eligible reviewer
supersedes every active review of the revision (record_revision_review). A changed head or policy keeps neutral wording.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.models.database import GithubRequiredCheckWatch, MailTeamMember
from app.services.factory_verifying_wait import SUMMARIES, explain_verifying, load_verifying_facts
from tests.factory.test_waiting_on_verifying import GREEN, NEGATIVE, NOW, _disable, _revise, _set, _world

pytestmark = [pytest.mark.invariant, pytest.mark.asyncio]

OTHER_HEAD = "b" * 40


async def _explain(store, change):
    async with store.maker() as db:
        world = await _world(store, db)
        await _revise(db, store, world, **NEGATIVE)
        await change(db, world)
        await db.flush()
        facts = (await load_verifying_facts(db, [(world.item, world.scope, world.team)], NOW))[world.item.id]
        return explain_verifying(facts, NOW)


async def _assignment_changed(db, w):
    _set(w.watch, reviewer_member_id=w.v2.member.id)


async def _head_changed(db, w):
    # The PR moved on: a compatible watch exists at the new head, the negative review stays at the old one.
    w.item.verification_head_sha = OTHER_HEAD
    db.add(GithubRequiredCheckWatch(work_item_id=w.item.id, dispatch_nonce="nonce-1", scope_revision=1, pr_number=41,
        head_sha=OTHER_HEAD, owner_slot_id=w.item.owner_slot_id, policy_digest=w.watch.policy_digest,
        reviewer_member_id=w.v2.member.id, checks=GREEN, observed_at=NOW, changed_at=NOW))


async def _policy_changed(db, w):
    _set(w.watch, policy_digest="a-policy-that-is-no-longer-in-force", reviewer_member_id=w.v2.member.id)


async def _author_disabled(db, w):
    _disable(w)


async def _author_and_replacement_disabled(db, w):
    _disable(w)
    w.v2.slot.enabled = False


async def _unchanged(db, w):
    return None


def _second_row(w, verifier, *, newer):
    """Another Mail member row in the verifier's slot. The check watch binds no member of such a slot."""
    return MailTeamMember(identity_key=f"second-{verifier.slot.id}", repo_id="fixture", repo_name="shared", repo_path="/x",
                          display_name="Second", participant_kind="team_slot", team_preset_id=w.team.id,
                          team_slot_id=verifier.slot.id,
                          updated_at=datetime.utcnow() + (timedelta(days=1) if newer else -timedelta(days=1)))


async def _author_disabled_replacement_slot_ambiguous(db, w):
    _disable(w)
    db.add(_second_row(w, w.v2, newer=False))


async def _assignment_changed_author_slot_ambiguous(db, w):
    # The author is still the slot's newest member, so the newest-row rule alone would call them restorable.
    _set(w.watch, reviewer_member_id=w.v2.member.id)
    db.add(_second_row(w, w.v1, newer=False))


async def _author_disabled_replacement_unambiguous(db, w):
    _disable(w)
    db.add(_second_row(w, w.v1, newer=False))  # an ambiguous author slot does not hide a bindable replacement


CASES = [
    ("assignment only: the Leader restores the reviewer", _assignment_changed,
     ("leader", "negative_review_reviewer_changed")),
    ("a changed head offers no reassignment", _head_changed, ("verifier", "verifier_acceptance_missing")),
    ("a changed policy offers no reassignment", _policy_changed, ("unknown", "review_state_unclear")),
    ("a disabled author with an eligible replacement", _author_disabled, ("leader", "negative_review_replacement_available")),
    ("a disabled author with no eligible replacement stays neutral", _author_and_replacement_disabled,
     ("unknown", "review_state_unclear")),
    ("the bound reviewer's own negative is still the owner's", _unchanged, ("owner", "changes_requested")),
    ("a replacement whose slot has two member rows cannot be bound", _author_disabled_replacement_slot_ambiguous,
     ("unknown", "review_state_unclear")),
    ("an author whose slot has two member rows cannot be restored", _assignment_changed_author_slot_ambiguous,
     ("unknown", "review_state_unclear")),
    ("a single-member replacement is still named", _author_disabled_replacement_unambiguous,
     ("leader", "negative_review_replacement_available")),
]


@pytest.mark.parametrize(("case", "change", "expected"), CASES, ids=[case for case, _, _ in CASES])
async def test_recovery_wording_matches_the_available_action(factory_store, case, change, expected):
    result = await _explain(factory_store, change)
    assert (result.actor, result.reason_code) == expected, case
    assert result.summary == SUMMARIES[result.reason_code]
    if result.reason_code not in ("negative_review_reviewer_changed", "negative_review_replacement_available"):
        assert "assignment" not in result.summary and "replacement" not in result.summary, case


def test_no_recovery_wording_presents_cancellation_as_required():
    assert "Restore the reviewer assignment" in SUMMARIES["negative_review_reviewer_changed"]
    assert "cancelling the revision is not required" in SUMMARIES["negative_review_replacement_available"]
    assert not any("only option" in text or "must cancel" in text for text in SUMMARIES.values())
