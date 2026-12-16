"""Who a verifying item waits on (#2140), decided from facts the factory stored at the item's current head.

The Work page applies the rules that already exist and keeps no gate of its own. Every row counts only if it matches the
item's own dispatch nonce, PR, scope revision and head. A fact that was not observed, is duplicated, conflicts with another,
or cannot be matched never names an actor: the answer is a specific reason code and the UI shows "Not determined".

The latest active verdict continues to drive the wait state. The Work page can also show the facts recorded
for each kind when the current head is known.
"""
from __future__ import annotations

import string
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import or_, select

from app.config import settings
from app.models import factory_schemas as wire
from app.models.database import (
    AgentTeamSlot, GithubAttemptScopeRevision, GithubHeadReview, GithubRequiredCheckWatch, GithubRevisionReview, MailTeamMember,
)
from app.models.schemas import DEFAULT_HEAD_VERIFIER_ROLES, ROLE_TRIM
from app.services.factory_delivery_policy import effective_policy
from app.services.github_ci_watch_service import _digest

SUMMARIES = {
    "checks_running": "Required checks are running.",
    "changes_requested": "Changes are requested at the current head.",
    "checks_failing": "A required check failed at the current head.",
    "pr_draft": "The pull request is a draft. The owner must mark it ready.",
    "verifier_acceptance_missing": "No verifier acceptance is recorded at the current head.",
    "verifier_acceptance_not_current": "The acceptance at the current head is not from a current verifier.",
    "head_changed_since_acceptance": "The head changed after the last acceptance.",
    "acceptance_recorded": "A verifier acceptance is recorded.",
    "revision_acceptance_unsettled": "An acceptance is recorded. The revision is not settled.",
    "review_state_unclear": "The review records at this head conflict or do not match this attempt.",
    # #2153: a changes-required revision review the bound reviewer cannot dispose of, at the current head and policy.
    "negative_review_reviewer_changed": ("A changes-required review is from a reviewer the watch no longer binds. "
                                         "Restore the reviewer assignment so that reviewer can withdraw or replace it."),
    "negative_review_replacement_available": ("A changes-required review is from a reviewer who can no longer act. "
                                              "An eligible replacement reviewer can supersede it with its own review; "
                                              "cancelling the revision is not required."),
    "no_head_recorded": "No verification head is recorded yet.",
    "checks_not_observed": "Required checks have not been observed at the current head.",
    "no_required_checks_recorded": "No required checks are recorded for the current head.",
    "checks_observation_stale": "The last check observation is out of date.",
    "checks_incomplete": "The check record does not cover every required check.",
    "checks_unreadable": "The required checks could not be read at the current head.",
    "checks_not_reported": "A required check has not reported at the current head.",
}

_DRAFT_NOTE = "PR #{number} is draft. The owner must mark it ready."
_FAILING = {"failure", "cancelled", "timed_out", "action_required", "startup_failure", "stale", "skipped", "neutral"}
_RESULTS = {"pending", "unknown", "success", *_FAILING}
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
# How the stored reviews at the head read, after matching: none, negative (the owner acts), accepted, unsettled (a
# revision acceptance is recorded), not_current, earlier_head (the verifier acts), reviewer_changed or replaceable
# (the Leader acts on a revision review the bound reviewer cannot dispose of, #2153) or unclear.


@dataclass(frozen=True)
class VerifyingFacts:
    """What the factory stored about one verifying item, already matched to its attempt, PR, revision and head."""
    head: str | None
    checks: tuple | None  # the matrix of the compatible watch; None when no watch matches
    required: tuple  # (name, app_slug) of each required check in the current policy
    observed_at: datetime | None
    unreadable: bool  # the current head has the unreadable-CI marker
    review: str
    draft: bool  # a fresh stored note says that this PR is a draft
    verifier_name: str | None = None  # the reviewer the watch binds, only while a current eligible verifier
    owner_name: str | None = None


def _check_state(facts: VerifyingFacts, now: datetime) -> str:
    """running, failing or green need complete, readable, fresh evidence. Anything else is a missing-evidence code."""
    if facts.checks is None:
        return "checks_not_observed"
    if not facts.required:
        return "no_required_checks_recorded"
    if facts.unreadable:
        return "checks_unreadable"
    limit = timedelta(seconds=max(300, 5 * settings.github_dispatch_interval_seconds))
    if facts.observed_at is None or now - facts.observed_at > limit:
        return "checks_observation_stale"
    # Count rows by recognizable required identity before any result is read. A duplicated identity is ambiguous in
    # either order and whatever its results; a row that names no required check is malformed.
    rows, malformed = defaultdict(list), False
    for row in facts.checks:
        name, slug = (row.get("name"), row.get("app_slug")) if isinstance(row, dict) else (None, None)
        if isinstance(name, str) and isinstance(slug, str) and (name, slug) in facts.required:
            rows[(name, slug)].append(row.get("result"))
        else:
            malformed = True
    results = {key: values[0] for key, values in rows.items()
               if len(values) == 1 and isinstance(values[0], str) and values[0] in _RESULTS}
    if "pending" in results.values():
        return "running"
    if any(state in _FAILING for state in results.values()):
        return "failing"
    if malformed or set(results) != set(facts.required):
        return "checks_incomplete"
    if any(state != "success" for state in results.values()):
        return "checks_not_reported"
    return "green"


def explain_verifying(facts: VerifyingFacts | None, now: datetime) -> wire.WaitingActor:
    """The issue's order. A running check wins. Then a known owner action. Then the reviews. Then the verifier."""
    def result(actor, code, name=None):
        return wire.WaitingActor(actor=actor, reason_code=code, summary=SUMMARIES[code], name=name)

    if facts is None:
        return result("unknown", "no_head_recorded")
    if not facts.head:
        # With no head there is no review row to match, so a fresh draft note is still the owner's step.
        return result("owner", "pr_draft", facts.owner_name) if facts.draft else result("unknown", "no_head_recorded")
    state = _check_state(facts, now)
    if state == "running":
        return result("ci", "checks_running")
    if state == "failing":
        return result("owner", "checks_failing", facts.owner_name)
    if facts.review == "negative":
        return result("owner", "changes_requested", facts.owner_name)
    if facts.review == "reviewer_changed":
        return result("leader", "negative_review_reviewer_changed")
    if facts.review == "replaceable":
        return result("leader", "negative_review_replacement_available")
    if facts.review == "unclear":
        return result("unknown", "review_state_unclear")
    if facts.draft and facts.review == "none":
        return result("owner", "pr_draft", facts.owner_name)
    if state != "green":
        return result("unknown", state)
    if facts.review in ("accepted", "unsettled"):
        return result("unknown", "acceptance_recorded" if facts.review == "accepted" else "revision_acceptance_unsettled")
    code = {"not_current": "verifier_acceptance_not_current", "earlier_head": "head_changed_since_acceptance"}.get(
        facts.review, "verifier_acceptance_missing")
    return result("verifier", code, facts.verifier_name)


def _role(value) -> str:
    return (value or "").strip(ROLE_TRIM).translate(_ASCII_LOWER)


def _join(revision: str, head: str) -> str:
    """The revision-review reading and the head-review reading of the same head.

    An acceptance of an earlier head is history: current evidence replaces it. A settled revision review ("accepted" or
    "not_current") counts only when no head review exists at this head, as the acceptance gate reads it.
    """
    if revision == "none" or revision == head:
        return head
    if head in ("none", "earlier_head"):
        return revision
    if revision in ("accepted", "not_current") and head in ("accepted", "not_current", "negative", "unclear"):
        return head
    return "unsettled" if {revision, head} == {"unsettled", "accepted"} else "unclear"


def observed_head(item) -> str | None:
    return next((sha for sha in (item.verification_head_sha, item.last_verified_sha)
                 if isinstance(sha, str) and len(sha) == 40 and set(sha) <= set("0123456789abcdef")), None)


async def load_active_head_reviews(db, item_ids):
    """Active facts for a page of work items in recording order."""
    reviews = defaultdict(list)
    if item_ids:
        for row in (await db.execute(select(GithubHeadReview.work_item_id, GithubHeadReview.dispatch_nonce,
                GithubHeadReview.pr_number, GithubHeadReview.head_sha, GithubHeadReview.review_kind,
                GithubHeadReview.verdict, GithubHeadReview.reviewer_member_id)
                .where(GithubHeadReview.work_item_id.in_(item_ids), GithubHeadReview.status == "active")
                .order_by(GithubHeadReview.id))).all():
            reviews[row.work_item_id].append(row)
    return reviews


async def load_verifying_facts(db, rows, now: datetime, *, head_reviews=None) -> dict[int, VerifyingFacts]:
    """Batched reads for the verifying items of one page. The number of statements does not grow with the rows."""
    verifying = [(item, scope, team) for item, scope, team in rows if item.dispatch_status == "verifying"]
    if not verifying:
        return {}
    ids = [item.id for item, _, _ in verifying]
    heads = {item.id: observed_head(item) for item, _, _ in verifying}
    watches = defaultdict(list)
    for watch in (await db.scalars(select(GithubRequiredCheckWatch).where(GithubRequiredCheckWatch.work_item_id.in_(ids))
                                   .order_by(GithubRequiredCheckWatch.id))).all():
        watches[watch.work_item_id].append(watch)
    if head_reviews is None:
        head_reviews = await load_active_head_reviews(db, ids)
    revised = [item.id for item, _, _ in verifying if item.active_scope_revision > 0]
    revision_rows = defaultdict(list)
    if revised:
        # Selected by the revision they belong to, as the settlement service does, then matched to the item.
        for row in (await db.execute(
                select(GithubRevisionReview.id.label("review_id"), GithubRevisionReview.work_item_id.label("review_item"),
                       GithubRevisionReview.dispatch_nonce.label("review_nonce"), GithubRevisionReview.head_sha.label("review_head"),
                       GithubRevisionReview.reviewer_member_id, GithubRevisionReview.watch_id,
                       GithubRevisionReview.expected_lease_token_hash.label("review_lease"),
                       GithubRevisionReview.status.label("review_status"), GithubRevisionReview.verdict.label("review_verdict"),
                       GithubRevisionReview.settled_by_member_id.label("settled_by"),
                       GithubAttemptScopeRevision.work_item_id.label("rev_item"),
                       GithubAttemptScopeRevision.dispatch_nonce.label("rev_nonce"), GithubAttemptScopeRevision.revision,
                       GithubAttemptScopeRevision.owner_slot_id.label("rev_owner"), GithubAttemptScopeRevision.phase,
                       GithubAttemptScopeRevision.status.label("rev_status"), GithubAttemptScopeRevision.completed_at,
                       GithubAttemptScopeRevision.submitted_head_sha,
                       GithubAttemptScopeRevision.expected_lease_token_hash.label("rev_lease"),
                       GithubRequiredCheckWatch.work_item_id.label("watch_item"),
                       GithubRequiredCheckWatch.dispatch_nonce.label("watch_nonce"),
                       GithubRequiredCheckWatch.scope_revision.label("watch_revision"),
                       GithubRequiredCheckWatch.pr_number.label("watch_pr"),
                       GithubRequiredCheckWatch.owner_slot_id.label("watch_owner"),
                       GithubRequiredCheckWatch.head_sha.label("watch_head"))
                .select_from(GithubRevisionReview)
                .join(GithubAttemptScopeRevision, GithubAttemptScopeRevision.id == GithubRevisionReview.revision_id)
                .join(GithubRequiredCheckWatch, GithubRequiredCheckWatch.id == GithubRevisionReview.watch_id)
                .where(GithubAttemptScopeRevision.work_item_id.in_(revised),
                       GithubRevisionReview.status.in_(("active", "consumed"))))).all():
            revision_rows[row.rev_item].append(row)

    def watch_for(item, scope, head):
        try:
            policy = effective_policy(item, scope)
        except ValueError:
            return (), None
        required = tuple((check.name, check.app_slug) for check in policy.required_checks)
        digest = _digest(policy)
        match = [w for w in watches.get(item.id, ()) if w.dispatch_nonce == item.dispatch_nonce
                 and w.scope_revision == item.active_scope_revision and w.head_sha == head and w.pr_number == item.pr_number
                 and w.owner_slot_id == item.owner_slot_id and w.policy_digest == digest]
        return required, (match[-1] if match else None)

    chosen = {item.id: watch_for(item, scope, heads[item.id]) if heads[item.id] else ((), None) for item, scope, _ in verifying}
    # #2153: the verifiers of a revised item's team, so a negative review can name an eligible replacement.
    preset_ids = {scope.preset_id for item, scope, _ in verifying if item.active_scope_revision > 0}
    member_ids = {value for item, _, _ in verifying
                  for value in (chosen[item.id][1].reviewer_member_id if chosen[item.id][1] else None,
                                *(r.reviewer_member_id for r in head_reviews.get(item.id, ())),
                                *(r.reviewer_member_id for r in revision_rows.get(item.id, ())))
                  if value is not None}
    members, latest, candidates, team_rows = {}, {}, defaultdict(list), defaultdict(int)
    if member_ids or preset_ids:
        for row in (await db.execute(select(MailTeamMember.id, MailTeamMember.team_preset_id, AgentTeamSlot.id.label("slot_id"),
                AgentTeamSlot.preset_id, AgentTeamSlot.enabled, AgentTeamSlot.role, AgentTeamSlot.display_name)
                .join(AgentTeamSlot, AgentTeamSlot.id == MailTeamMember.team_slot_id)
                .where(or_(MailTeamMember.id.in_(member_ids), MailTeamMember.team_preset_id.in_(preset_ids))))).all():
            members[row.id] = row
            if row.team_preset_id in preset_ids:
                candidates[row.team_preset_id].append(row.id)
        slot_ids = {row.slot_id for row in members.values()}
        for row in (await db.execute(select(MailTeamMember.team_slot_id, MailTeamMember.id, MailTeamMember.updated_at,
                                            MailTeamMember.team_preset_id)
                .where(MailTeamMember.team_slot_id.in_(slot_ids)))).all() if slot_ids else ():
            if row.team_slot_id not in latest or (row.updated_at, row.id) > latest[row.team_slot_id][0]:
                latest[row.team_slot_id] = ((row.updated_at, row.id), row.id)
            team_rows[(row.team_slot_id, row.team_preset_id)] += 1

    def eligible(member_id, item, scope, team) -> bool:
        """The acceptance gate's rule for a verifier (github_head_acceptance_service.current_reviewer)."""
        member = members.get(member_id)
        roles = DEFAULT_HEAD_VERIFIER_ROLES if scope.verifier_roles is None else scope.verifier_roles
        return bool(member is not None and member.team_preset_id == scope.preset_id and member.preset_id == scope.preset_id
                    and member.enabled and _role(member.role) in roles and member.slot_id != item.owner_slot_id
                    and member.slot_id != team.leader_slot_id and latest.get(member.slot_id, (None, None))[1] == member_id)

    def bindable(member_id, item, scope, team) -> bool:
        """#2153: the check watch can bind this reviewer (GithubCiWatchService._member): one member row in the slot."""
        member = members.get(member_id)
        return (eligible(member_id, item, scope, team) and member is not None
                and team_rows.get((member.slot_id, scope.preset_id)) == 1)

    def head_reading(item, scope, team, head) -> str:
        mine = [r for r in head_reviews.get(item.id, ()) if r.dispatch_nonce == item.dispatch_nonce and r.pr_number == item.pr_number]
        at_head = [r for r in mine if r.head_sha == head]
        if not at_head:
            return "earlier_head" if any(r.verdict == "accepted" for r in mine) else "none"
        review = at_head[-1]  # Match the merge gate's latest-active-verdict rule across kinds.
        current = eligible(review.reviewer_member_id, item, scope, team)
        if review.verdict == "accepted":
            return "accepted" if current else "not_current"
        return "negative" if current else "unclear"

    def revision_reading(item, scope, team, head, watch, bound) -> str:
        """Every row of this item's revision at this head must match the attempt, or the reading is unclear."""
        readings = set()
        for r in revision_rows.get(item.id, ()):
            if r.revision != item.active_scope_revision or head not in (r.review_head, r.submitted_head_sha):
                continue  # another revision or head: not evidence about this one
            matched = (r.rev_item == item.id and r.rev_nonce == item.dispatch_nonce and r.review_item == item.id
                       and r.review_nonce == item.dispatch_nonce and r.review_head == head and r.rev_owner == item.owner_slot_id
                       and r.review_lease == r.rev_lease and r.phase == "implementation" and r.submitted_head_sha == head
                       and watch is not None and r.watch_id == watch.id and r.watch_item == item.id
                       and r.watch_nonce == item.dispatch_nonce and r.watch_revision == item.active_scope_revision
                       and r.watch_pr == item.pr_number and r.watch_owner == item.owner_slot_id and r.watch_head == head)
            if not matched:
                readings.add("unclear")
            elif r.review_status == "active" and r.review_verdict == "accepted" and r.rev_status == "submitted":
                readings.add("unsettled")
            elif (r.review_status == "consumed" and r.review_verdict == "accepted" and r.settled_by is not None
                    and r.rev_status == "completed" and r.completed_at is not None):
                # The gate needs a fresh eligible acceptance: a settled review of a verifier who can no longer act is stale.
                readings.add("accepted" if eligible(r.reviewer_member_id, item, scope, team) else "not_current")
            elif r.review_status == "active" and r.review_verdict == "changes_required" and r.rev_status == "submitted":
                # Only the reviewer the watch binds can dispose of it; any other reviewer's negative is not the owner's step.
                # #2153: the row matches the current head and policy, so a reassignment is a real route. The author can
                # withdraw once the watch binds them again, or an eligible replacement's own review supersedes it. Both
                # routes need a reviewer the watch can bind; an ambiguous slot keeps the neutral reading.
                if bound is not None and r.reviewer_member_id == bound and eligible(bound, item, scope, team):
                    readings.add("negative")
                elif bindable(r.reviewer_member_id, item, scope, team):
                    readings.add("reviewer_changed")
                elif not eligible(r.reviewer_member_id, item, scope, team) and any(
                        bindable(member_id, item, scope, team) for member_id in candidates.get(scope.preset_id, ())
                        if member_id != r.reviewer_member_id):
                    readings.add("replaceable")
                else:
                    readings.add("unclear")
            else:
                readings.add("unclear")
        return readings.pop() if len(readings) == 1 else "unclear" if readings else "none"

    fresh = timedelta(seconds=max(120, 2 * settings.github_dispatch_interval_seconds))
    result = {}
    for item, scope, team in verifying:
        head = heads[item.id]
        required, watch = chosen[item.id]
        bound = watch.reviewer_member_id if watch else None
        usable = watch is not None and isinstance(watch.checks, list)
        review = "none"
        if head and item.pr_number is not None:
            review = _join(revision_reading(item, scope, team, head, watch, bound) if item.active_scope_revision > 0 else "none",
                           head_reading(item, scope, team, head))
        result[item.id] = VerifyingFacts(
            head=head, checks=tuple(watch.checks) if usable else None, required=required,
            observed_at=watch.observed_at if usable else None,
            unreadable=bool(head and item.checks_unavailable_since is not None and item.checks_unavailable_head_sha == head),
            review=review,
            draft=bool(item.pr_number is not None and item.status_note == _DRAFT_NOTE.format(number=item.pr_number)
                       and item.updated_at is not None and now - item.updated_at <= fresh),
            verifier_name=members[bound].display_name if bound is not None and eligible(bound, item, scope, team) else None,
        )
    return result
