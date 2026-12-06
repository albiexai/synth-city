"""Who a verifying item waits on (#2140), decided from facts the factory stored at the item's current head.

The Work page applies the gates that already exist; it keeps no copy of its own. Every fact is read in a batch and
matched to the item's own attempt, PR, scope revision and head before it counts:

- checks: the watch rules of github_ci_watch_service (identity, owner slot and current policy digest), the complete
  required matrix, and the current-head unreadable marker;
- acceptance: the rules of github_head_acceptance_service.gate_note (the latest active head review, a current eligible
  verifier, and a settled revision acceptance).

A fact that was not observed is never read as a known result. Facts that cannot name an actor give a specific code.
"""
from __future__ import annotations

import string
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select

from app.config import settings
from app.models import factory_schemas as wire
from app.models.database import (
    AgentTeamSlot, GithubAttemptScopeRevision, GithubHeadReview, GithubRequiredCheckWatch, GithubRevisionReview,
    MailTeamMember,
)
from app.models.schemas import DEFAULT_HEAD_VERIFIER_ROLES, ROLE_TRIM
from app.services.factory_delivery_policy import effective_policy
from app.services.github_ci_watch_service import _digest

SUMMARIES = {
    "checks_running": "Required checks are running.",
    "changes_requested": "Changes are requested at the current head.",
    "checks_failing": "A required check failed at the current head.",
    "pr_draft": "The owner must mark the PR ready.",
    "verifier_acceptance_missing": "No verifier acceptance is recorded at the current head.",
    "verifier_acceptance_not_current": "The acceptance at the current head is not from a current verifier.",
    "no_head_recorded": "No verification head is recorded yet.",
    "checks_not_observed": "Required checks have not been observed at the current head.",
    "no_required_checks_recorded": "No required checks are recorded for the current head.",
    "checks_observation_stale": "The last check observation is out of date.",
    "checks_incomplete": "The check record does not cover every required check.",
    "checks_unreadable": "The required checks could not be read at the current head.",
    "checks_not_reported": "A required check has not reported at the current head.",
    "accepted_awaiting_merge": "Accepted at the current head; waiting for the merge gates.",
}

_DRAFT_NOTE = "PR #{number} is draft. The owner must mark it ready."
_FAILING = {"failure", "cancelled", "timed_out", "action_required", "startup_failure", "stale", "skipped", "neutral"}
_RESULTS = {"pending", "unknown", "success", *_FAILING}
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


@dataclass(frozen=True)
class VerifyingFacts:
    """What the factory stored about one verifying item, already matched to its attempt, PR, revision and head."""
    head: str | None
    owner_name: str | None
    checks: tuple | None  # the matrix of the compatible watch; None when no watch matches
    required: tuple  # (name, app_slug) of each required check in the current policy
    observed_at: datetime | None
    unreadable: bool  # the current head has the unreadable-CI marker
    bound_member_id: int | None  # the reviewer that the compatible watch binds to this head
    bound_name: str | None  # only when that member is on the item's team
    verdict: str | None  # the latest active head review at this PR and head: accepted or changes_required
    verdict_member_id: int | None
    verdict_current: bool  # that reviewer is a current eligible verifier
    settled_member_id: int | None  # the reviewer of a consumed accepted revision review under the gate's conditions
    settled_current: bool
    draft: bool  # a fresh stored note says that this PR is a draft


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
    results, malformed = {}, False
    for row in facts.checks:
        valid = (isinstance(row, dict) and isinstance(row.get("name"), str) and isinstance(row.get("app_slug"), str)
                 and row.get("result") in _RESULTS)
        key = (row["name"], row["app_slug"]) if valid else None
        if not valid or key in results or key not in facts.required:
            malformed = True
            continue
        results[key] = row["result"]
    # A row that was read is positive evidence even when the matrix is incomplete.
    if "pending" in results.values():
        return "running"
    if any(state in _FAILING for state in results.values()):
        return "failing"
    if malformed or set(results) != set(facts.required):
        return "checks_incomplete"
    if any(state != "success" for state in results.values()):
        return "checks_not_reported"
    return "green"


def _acceptance(facts: VerifyingFacts) -> tuple[str, str | None]:
    """The code and the named verifier, from the existing acceptance rules. Needs complete green checks."""
    bound = facts.bound_member_id
    name = facts.bound_name if bound is not None else None
    if facts.verdict == "accepted":
        member, current = facts.verdict_member_id, facts.verdict_current
    elif facts.verdict is None and facts.settled_member_id is not None:
        member, current = facts.settled_member_id, facts.settled_current
    else:
        return "verifier_acceptance_missing", name
    if not current:
        return "verifier_acceptance_not_current", name
    if bound is not None and member != bound:
        return "verifier_acceptance_missing", name  # the reviewer that the watch binds has not accepted yet
    return "accepted_awaiting_merge", None


def explain_verifying(facts: VerifyingFacts | None, now: datetime) -> wire.WaitingActor:
    """The issue's order. A running check wins. Then a known owner action. Then missing evidence. Then acceptance."""
    def result(actor, code, name=None):
        return wire.WaitingActor(actor=actor, reason_code=code, summary=SUMMARIES[code], name=name)

    if facts is None or not facts.head:
        return result("unknown", "no_head_recorded")
    state = _check_state(facts, now)
    if state == "running":
        return result("ci", "checks_running")
    if facts.verdict == "changes_required":
        return result("owner", "changes_requested", facts.owner_name)
    if state == "failing":
        return result("owner", "checks_failing", facts.owner_name)
    bound = facts.bound_member_id
    reviewed = bound is not None and bound in (facts.verdict_member_id, facts.settled_member_id)
    if facts.draft and (bound is None or reviewed):  # no review is still asked for: only the owner can move it
        return result("owner", "pr_draft", facts.owner_name)
    if state != "green":
        return result("unknown", state)
    code, name = _acceptance(facts)
    return result("verifier" if code != "accepted_awaiting_merge" else "unknown", code, name)


def _role(value) -> str:
    return (value or "").strip(ROLE_TRIM).translate(_ASCII_LOWER)


async def load_verifying_facts(db, rows, now: datetime) -> dict[int, VerifyingFacts]:
    """Batched reads for the verifying items of one page. The number of statements does not grow with the rows."""
    verifying = [(item, scope, team) for item, scope, team in rows if item.dispatch_status == "verifying"]
    if not verifying:
        return {}
    ids = [item.id for item, _, _ in verifying]
    heads = {item.id: next((sha for sha in (item.verification_head_sha, item.last_verified_sha)
                            if isinstance(sha, str) and len(sha) == 40 and set(sha) <= set("0123456789abcdef")), None)
             for item, _, _ in verifying}
    watches = defaultdict(list)
    for watch in (await db.scalars(select(GithubRequiredCheckWatch)
                                   .where(GithubRequiredCheckWatch.work_item_id.in_(ids))
                                   .order_by(GithubRequiredCheckWatch.id))).all():
        watches[watch.work_item_id].append(watch)
    reviews = defaultdict(list)
    for row in (await db.execute(select(GithubHeadReview.work_item_id, GithubHeadReview.dispatch_nonce,
            GithubHeadReview.pr_number, GithubHeadReview.head_sha, GithubHeadReview.verdict,
            GithubHeadReview.reviewer_member_id).where(GithubHeadReview.work_item_id.in_(ids),
            GithubHeadReview.status == "active").order_by(GithubHeadReview.id))).all():
        reviews[row.work_item_id].append(row)
    revised = [item.id for item, _, _ in verifying if item.active_scope_revision > 0]
    settled = defaultdict(list)
    if revised:
        for row in (await db.execute(
                select(GithubRevisionReview.work_item_id, GithubRevisionReview.dispatch_nonce, GithubRevisionReview.head_sha,
                       GithubRevisionReview.reviewer_member_id, GithubRevisionReview.expected_lease_token_hash.label("review_lease"),
                       GithubRevisionReview.status.label("review_status"), GithubRevisionReview.verdict.label("review_verdict"),
                       GithubRevisionReview.settled_by_member_id.label("settled_by"),
                       GithubAttemptScopeRevision.dispatch_nonce.label("rev_nonce"), GithubAttemptScopeRevision.revision,
                       GithubAttemptScopeRevision.owner_slot_id.label("rev_owner"), GithubAttemptScopeRevision.phase,
                       GithubAttemptScopeRevision.status.label("rev_status"), GithubAttemptScopeRevision.completed_at,
                       GithubAttemptScopeRevision.submitted_head_sha, GithubAttemptScopeRevision.expected_lease_token_hash.label("rev_lease"),
                       GithubRequiredCheckWatch.work_item_id.label("watch_item"), GithubRequiredCheckWatch.dispatch_nonce.label("watch_nonce"),
                       GithubRequiredCheckWatch.scope_revision.label("watch_revision"), GithubRequiredCheckWatch.pr_number.label("watch_pr"),
                       GithubRequiredCheckWatch.owner_slot_id.label("watch_owner"), GithubRequiredCheckWatch.head_sha.label("watch_head"))
                .select_from(GithubRevisionReview)
                .join(GithubAttemptScopeRevision, GithubAttemptScopeRevision.id == GithubRevisionReview.revision_id)
                .join(GithubRequiredCheckWatch, GithubRequiredCheckWatch.id == GithubRevisionReview.watch_id)
                .where(GithubRevisionReview.work_item_id.in_(revised),
                       GithubRevisionReview.status.in_(("active", "consumed"))))).all():
            settled[row.work_item_id].append(row)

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

    def latest_review(item, head):
        match = [r for r in reviews.get(item.id, ()) if r.dispatch_nonce == item.dispatch_nonce
                 and r.pr_number == item.pr_number and r.head_sha == head]
        return match[-1] if match else None

    def revision_reviews(item, head):
        """The revision reviews that belong to this attempt, revision and head: (settled acceptance, open verdict)."""
        settled_row, open_row = None, None
        for r in settled.get(item.id, ()):
            if not (r.dispatch_nonce == item.dispatch_nonce and r.head_sha == head and r.rev_nonce == item.dispatch_nonce
                    and r.revision == item.active_scope_revision and r.rev_owner == item.owner_slot_id
                    and r.review_lease == r.rev_lease and r.watch_item == item.id and r.watch_nonce == item.dispatch_nonce
                    and r.watch_revision == item.active_scope_revision and r.watch_pr == item.pr_number
                    and r.watch_owner == item.owner_slot_id and r.watch_head == head):
                continue
            if r.review_status == "active":
                open_row = r
            elif (r.review_status == "consumed" and r.review_verdict == "accepted" and r.settled_by is not None
                    and r.phase == "implementation" and r.rev_status == "completed" and r.completed_at is not None
                    and r.submitted_head_sha == head):
                settled_row = r
        return settled_row, open_row

    chosen = {}
    for item, scope, _ in verifying:
        head = heads[item.id]
        required, watch = watch_for(item, scope, head) if head else ((), None)
        review = latest_review(item, head) if head else None
        rev, opened = revision_reviews(item, head) if head and item.active_scope_revision > 0 else (None, None)
        chosen[item.id] = (head, required, watch, review, rev, opened)
    member_ids = {value for _, _, watch, review, rev, opened in chosen.values()
                  for value in (watch.reviewer_member_id if watch else None, review.reviewer_member_id if review else None,
                                rev.reviewer_member_id if rev else None, opened.reviewer_member_id if opened else None)
                  if value is not None}
    members, latest = {}, {}
    if member_ids:
        for row in (await db.execute(select(MailTeamMember.id, MailTeamMember.team_preset_id, AgentTeamSlot.id.label("slot_id"),
                AgentTeamSlot.preset_id, AgentTeamSlot.enabled, AgentTeamSlot.role, AgentTeamSlot.display_name)
                .join(AgentTeamSlot, AgentTeamSlot.id == MailTeamMember.team_slot_id)
                .where(MailTeamMember.id.in_(member_ids)))).all():
            members[row.id] = row
        slot_ids = {row.slot_id for row in members.values()}
        if slot_ids:
            for row in (await db.execute(select(MailTeamMember.team_slot_id, MailTeamMember.id, MailTeamMember.updated_at)
                    .where(MailTeamMember.team_slot_id.in_(slot_ids)))).all():
                if row.team_slot_id not in latest or (row.updated_at, row.id) > latest[row.team_slot_id][0]:
                    latest[row.team_slot_id] = ((row.updated_at, row.id), row.id)

    def eligible(member_id, item, scope, team) -> bool:
        member = members.get(member_id)
        roles = DEFAULT_HEAD_VERIFIER_ROLES if scope.verifier_roles is None else scope.verifier_roles
        return bool(member is not None and member.team_preset_id == scope.preset_id and member.preset_id == scope.preset_id
                    and member.enabled and _role(member.role) in roles and member.slot_id != item.owner_slot_id
                    and member.slot_id != team.leader_slot_id and latest.get(member.slot_id, (None, None))[1] == member_id)

    fresh = timedelta(seconds=max(120, 2 * settings.github_dispatch_interval_seconds))
    result = {}
    for item, scope, team in verifying:
        head, required, watch, review, rev, opened = chosen[item.id]
        bound = watch.reviewer_member_id if watch else None
        named = members.get(bound)
        result[item.id] = VerifyingFacts(
            head=head, owner_name=None, checks=tuple(watch.checks) if watch else None, required=required,
            observed_at=watch.observed_at if watch else None,
            unreadable=bool(head and item.checks_unavailable_since is not None and item.checks_unavailable_head_sha == head),
            bound_member_id=bound,
            bound_name=named.display_name if named is not None and named.team_preset_id == team.id and named.preset_id == team.id else None,
            verdict=("changes_required" if opened is not None and opened.review_verdict == "changes_required"
                     else review.verdict if review else None),
            verdict_member_id=review.reviewer_member_id if review else None,
            verdict_current=bool(review and eligible(review.reviewer_member_id, item, scope, team)),
            settled_member_id=rev.reviewer_member_id if rev else None,
            settled_current=bool(rev and eligible(rev.reviewer_member_id, item, scope, team)),
            draft=bool(item.pr_number is not None and item.status_note == _DRAFT_NOTE.format(number=item.pr_number)
                       and item.updated_at is not None and now - item.updated_at <= fresh),
        )
    return result
