"""Who a verifying item waits on (#2140), decided from facts the factory stored at the item's current head.

The Work page applies the gates that already exist; it keeps no copy of its own. Every fact is read in a batch and
matched to the item's own attempt, PR, scope revision and head before it counts:

- checks: the watch rules of github_ci_watch_service (identity, owner slot and current policy digest), the complete
  required matrix, and the current-head unreadable marker;
- acceptance: the rules of github_head_acceptance_service.gate_note (the latest active head review, a current eligible
  verifier, and a settled revision acceptance), plus the answer of the reviewer that the watch binds, from every source:
  an active head review, an open revision review (the Leader settles it next) and a settled revision review.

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
    GithubOwnerObservationPause, GithubWorkspace, MailTeamMember,
)
from app.models.schemas import DEFAULT_HEAD_VERIFIER_ROLES, ROLE_TRIM
from app.services.factory_delivery_policy import effective_policy
from app.services.github_approval_service import github_approval_service
from app.services.github_ci_watch_service import _digest

SUMMARIES = {
    "checks_running": "Required checks are running.",
    "changes_requested": "Changes are requested at the current head.",
    "checks_failing": "A required check failed at the current head.",
    "pr_draft": "The owner must mark the PR ready.",
    "verifier_acceptance_missing": "No verifier acceptance is recorded at the current head.",
    "verifier_acceptance_not_current": "The acceptance at the current head is not from a current verifier.",
    "revision_acceptance_unsettled": "The verifier accepted. The Leader must settle the revision.",
    "revision_negative_review_open": ("An open negative review blocks settlement. Its reviewer or the Leader must resolve it, "
                                      "or the Leader can cancel the revision."),
    "revision_negative_review_reviewer_unbound": ("The reviewer of an open negative review is no longer assigned. "
                                                  "The Leader must restore that assignment to resolve it."),
    "revision_negative_review_unresolvable": ("The reviewer of an open negative review can no longer act. "
                                              "Only cancelling the revision can resolve it."),
    "reviewer_unavailable": "The assigned verifier can no longer act. The Leader must assign another.",
    "no_head_recorded": "No verification head is recorded yet.",
    "checks_not_observed": "Required checks have not been observed at the current head.",
    "no_required_checks_recorded": "No required checks are recorded for the current head.",
    "checks_observation_stale": "The last check observation is out of date.",
    "checks_incomplete": "The check record does not cover every required check.",
    "checks_unreadable": "The required checks could not be read at the current head.",
    "checks_not_reported": "A required check has not reported at the current head.",
    "accepted_awaiting_merge": "Accepted at the current head; waiting for the merge gates.",
    "acceptance_recorded_not_settled": "An acceptance is recorded at this head, but the revision is not settled.",
}

_DRAFT_NOTE = "PR #{number} is draft. The owner must mark it ready."
_FAILING = {"failure", "cancelled", "timed_out", "action_required", "startup_failure", "stale", "skipped", "neutral"}
_RESULTS = {"pending", "unknown", "success", *_FAILING}
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


@dataclass(frozen=True)
class VerifyingFacts:
    """What the factory stored about one verifying item, already matched to its attempt, PR, revision and head."""
    head: str | None
    checks: tuple | None  # the matrix of the compatible watch; None when no usable watch matches
    required: tuple  # (name, app_slug) of each required check in the current policy
    observed_at: datetime | None
    unreadable: bool  # the current head has the unreadable-CI marker
    bound_member_id: int | None  # the reviewer that the compatible watch binds to this head
    bound_current: bool  # that member is a current eligible verifier
    bound_name: str | None  # only when bound_current
    changes_requested: bool  # the latest head review or a matched open revision review requires changes
    head_accepted: tuple  # (member_id, current) of the latest active head review, when it accepted
    head_declined: bool  # the latest active head review exists and did not accept
    settled: tuple  # (member_id, current) of every matched consumed accepted revision review
    open_accepted: tuple  # (member_id, current) of each active accepted review that fits the submitted revision
    blocking_negative_review: bool  # an active changes_required review of the submitted revision blocks settlement
    negative_state: str | None  # "reviewer_unbound" or "unresolvable": a negative review that nobody can dispose of, owner not named
    settle_ok: bool  # the stored requirements of the settlement other than the reviewer (workspace, participants, provenance)
    draft: bool  # a fresh stored note says that this PR is a draft
    owner_name: str | None = None
    leader_name: str | None = None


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
    results = {}
    for key, values in rows.items():
        if len(values) == 1 and isinstance(values[0], str) and values[0] in _RESULTS:
            results[key] = values[0]
    if "pending" in results.values():
        return "running"
    if any(state in _FAILING for state in results.values()):
        return "failing"
    if malformed or set(results) != set(facts.required):
        return "checks_incomplete"
    if any(state != "success" for state in results.values()):
        return "checks_not_reported"
    return "green"


def _settlement_pending(facts: VerifyingFacts) -> bool:
    """The Leader can settle now: the bound, current reviewer has an open acceptance and the stored requirements hold."""
    bound = facts.bound_member_id
    return bound is not None and facts.bound_current and (bound, True) in facts.open_accepted and facts.settle_ok


def _acceptance(facts: VerifyingFacts) -> tuple[str, str | None, str]:
    """(actor, code, name) from the acceptance gate's rules and the answer of the bound reviewer. Needs green checks."""
    bound = facts.bound_member_id
    if bound is None and facts.open_accepted:
        # A review waits for settlement, but the watch binds no reviewer: the Leader cannot settle until one is assigned.
        return "leader", "reviewer_unavailable", facts.leader_name
    if bound is not None and not facts.bound_current:
        return "leader", "reviewer_unavailable", facts.leader_name
    name = facts.bound_name if bound is not None else None
    # A settlement that the Leader can make now comes before any other acceptance of the same member: the revision
    # stays submitted until it is settled. An open negative review blocks the settlement itself.
    if _settlement_pending(facts):
        if facts.blocking_negative_review:
            return "leader", "revision_negative_review_open", facts.leader_name
        return "leader", "revision_acceptance_unsettled", facts.leader_name
    # The gate: the latest active head review decides; without one, a settled revision acceptance does.
    if facts.head_accepted or facts.head_declined:
        gate_ok = bool(facts.head_accepted) and facts.head_accepted[0][1]
        gate_stale = bool(facts.head_accepted) and not facts.head_accepted[0][1]
    else:
        gate_ok = any(current for _, current in facts.settled)
        gate_stale = bool(facts.settled) and not gate_ok
    answered = {member for member, current in (*facts.head_accepted, *facts.settled) if current}
    if bound is None:
        if gate_ok:
            return "unknown", "accepted_awaiting_merge", None
    elif gate_ok and bound in answered:
        return "unknown", "accepted_awaiting_merge", None
    if bound is not None and (bound, True) in facts.open_accepted:
        # The bound reviewer's acceptance is recorded, so branch 4 ("an acceptance is still missing") does not apply.
        # Only a stored prerequisite of the settlement is missing: say what is recorded, as a fact.
        return "unknown", "acceptance_recorded_not_settled", None
    if gate_stale or any(not current for _, current in facts.open_accepted) and not gate_ok:
        return "verifier", "verifier_acceptance_not_current", name
    return "verifier", "verifier_acceptance_missing", name


def explain_verifying(facts: VerifyingFacts | None, now: datetime) -> wire.WaitingActor:
    """The issue's order. A running check wins. Then a known owner action. Then missing evidence. Then acceptance."""
    def result(actor, code, name=None):
        return wire.WaitingActor(actor=actor, reason_code=code, summary=SUMMARIES[code], name=name)

    if facts is None or not facts.head:
        return result("unknown", "no_head_recorded")
    state = _check_state(facts, now)
    if state == "running":
        return result("ci", "checks_running")
    if facts.changes_requested:
        return result("owner", "changes_requested", facts.owner_name)
    if state == "failing":
        return result("owner", "checks_failing", facts.owner_name)
    if facts.negative_state and not _settlement_pending(facts):
        # A negative review blocks the revision and neither the reviewer nor the Leader can dispose of it by the usual route.
        return result("leader", f"revision_negative_review_{facts.negative_state}", facts.leader_name)
    bound = facts.bound_member_id
    answered = bound is not None and any(member == bound and current
                                         for member, current in (*facts.head_accepted, *facts.settled, *facts.open_accepted))
    # A draft is the owner's step only when no reviewer is still asked for: none is bound, or the current one answered.
    if facts.draft and (bound is None or (facts.bound_current and answered)):
        return result("owner", "pr_draft", facts.owner_name)
    if state != "green":
        return result("unknown", state)
    actor, code, name = _acceptance(facts)
    return result(actor, code, name)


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
    revision_rows = defaultdict(list)
    if revised:
        # Reviews are selected by the revision they belong to, as the settlement service does, and then matched to the item.
        for row in (await db.execute(
                select(GithubRevisionReview.id.label("review_id"), GithubRevisionReview.work_item_id.label("review_item"),
                       GithubRevisionReview.dispatch_nonce, GithubRevisionReview.head_sha,
                       GithubRevisionReview.reviewer_member_id, GithubRevisionReview.watch_id,
                       GithubRevisionReview.expected_lease_token_hash.label("review_lease"),
                       GithubRevisionReview.status.label("review_status"), GithubRevisionReview.verdict.label("review_verdict"),
                       GithubRevisionReview.settled_by_member_id.label("settled_by"),
                       GithubAttemptScopeRevision.work_item_id.label("rev_item"),
                       GithubAttemptScopeRevision.dispatch_nonce.label("rev_nonce"), GithubAttemptScopeRevision.revision,
                       GithubAttemptScopeRevision.owner_slot_id.label("rev_owner"), GithubAttemptScopeRevision.phase,
                       GithubAttemptScopeRevision.owner_member_id.label("rev_owner_member"),
                       GithubAttemptScopeRevision.expected_workspace_id.label("rev_workspace"),
                       GithubAttemptScopeRevision.status.label("rev_status"), GithubAttemptScopeRevision.completed_at,
                       GithubAttemptScopeRevision.submitted_head_sha, GithubAttemptScopeRevision.expected_lease_token_hash.label("rev_lease"),
                       GithubRequiredCheckWatch.work_item_id.label("watch_item"), GithubRequiredCheckWatch.dispatch_nonce.label("watch_nonce"),
                       GithubRequiredCheckWatch.scope_revision.label("watch_revision"), GithubRequiredCheckWatch.pr_number.label("watch_pr"),
                       GithubRequiredCheckWatch.owner_slot_id.label("watch_owner"), GithubRequiredCheckWatch.head_sha.label("watch_head"))
                .select_from(GithubRevisionReview)
                .join(GithubAttemptScopeRevision, GithubAttemptScopeRevision.id == GithubRevisionReview.revision_id)
                .join(GithubRequiredCheckWatch, GithubRequiredCheckWatch.id == GithubRevisionReview.watch_id)
                .where(GithubAttemptScopeRevision.work_item_id.in_(revised),
                       GithubRevisionReview.status.in_(("active", "consumed"))))).all():
            revision_rows[row.rev_item].append(row)

    leases, paused = {}, set()
    if revised:
        for row in (await db.execute(select(GithubWorkspace.leased_item_id, GithubWorkspace.id, GithubWorkspace.scope_id,
                GithubWorkspace.enabled, GithubWorkspace.lease_token).where(GithubWorkspace.leased_item_id.in_(revised)))).all():
            if isinstance(row.lease_token, str):
                leases[row.leased_item_id] = (row.id, github_approval_service.lease_token_hash(row.lease_token), row.scope_id, bool(row.enabled))
        paused = set((await db.scalars(select(GithubOwnerObservationPause.work_item_id).where(
            GithubOwnerObservationPause.work_item_id.in_(revised),
            GithubOwnerObservationPause.status.in_(("waiting", "paused"))))).all())

    # The slots whose current member matters: the owner's and the Leader's (the approval service's participants).
    slot_members = {}  # slot id -> (current member id, slot enabled, slot team)
    base_slots = ({item.owner_slot_id for item, _, _ in verifying if item.owner_slot_id is not None}
                  | {team.leader_slot_id for _, _, team in verifying if team.leader_slot_id is not None})
    if revised and base_slots:
        newest = {}
        for row in (await db.execute(select(MailTeamMember.team_slot_id, MailTeamMember.id, MailTeamMember.updated_at,
                AgentTeamSlot.enabled, AgentTeamSlot.preset_id).join(AgentTeamSlot, AgentTeamSlot.id == MailTeamMember.team_slot_id)
                .where(MailTeamMember.team_slot_id.in_(base_slots)))).all():
            if row.team_slot_id not in newest or (row.updated_at, row.id) > newest[row.team_slot_id][0]:
                newest[row.team_slot_id] = ((row.updated_at, row.id), row.id, bool(row.enabled), row.preset_id)
        slot_members = {slot: (value[1], value[2], value[3]) for slot, value in newest.items()}

    def watch_for(item, scope, head):
        try:
            policy = effective_policy(item, scope)
        except ValueError:
            return (), None, False
        required = tuple((check.name, check.app_slug) for check in policy.required_checks)
        digest = _digest(policy)
        match = [w for w in watches.get(item.id, ()) if w.dispatch_nonce == item.dispatch_nonce
                 and w.scope_revision == item.active_scope_revision and w.head_sha == head and w.pr_number == item.pr_number
                 and w.owner_slot_id == item.owner_slot_id and w.policy_digest == digest]
        # The settlement requires GitHub Actions as the provider of every required check.
        actions_only = bool(required) and all(slug == "github-actions" for _, slug in required)
        return required, (match[-1] if match else None), actions_only

    def latest_review(item, head):
        match = [r for r in reviews.get(item.id, ()) if r.dispatch_nonce == item.dispatch_nonce
                 and r.pr_number == item.pr_number and r.head_sha == head]
        return match[-1] if match else None

    def revision_reviews(item, head, watch):
        """The revision reviews of this item, attempt, revision and head.

        Returns (settled acceptances, open reviews, blocking). An open review is matched only if it also belongs to this
        item, to the submitted implementation revision the Leader would act on (workspace and current lease), and to the
        compatible watch of this head. `blocking` holds every active negative review of the submitted revision, found by
        the revision's id like the settlement service does, whatever its watch, head or reviewer.
        """
        settled, opened, blocking = [], [], []
        workspace_id, lease_hash = leases.get(item.id, (None, None, None, False))[:2]
        owner_member = slot_members.get(item.owner_slot_id, (None,))[0]
        for r in revision_rows.get(item.id, ()):
            same_revision = (r.rev_item == item.id and r.rev_nonce == item.dispatch_nonce
                             and r.revision == item.active_scope_revision)
            if (same_revision and r.review_status == "active" and r.review_verdict == "changes_required"
                    and r.rev_status == "submitted"):
                blocking.append(r)
            common = (same_revision and r.review_item == item.id and r.dispatch_nonce == item.dispatch_nonce and r.head_sha == head
                      and r.rev_owner == item.owner_slot_id and r.review_lease == r.rev_lease and r.watch_item == item.id
                      and r.watch_nonce == item.dispatch_nonce and r.watch_revision == item.active_scope_revision
                      and r.watch_pr == item.pr_number and r.watch_owner == item.owner_slot_id and r.watch_head == head)
            if not common:
                continue
            if r.review_status == "active":
                submitted = (r.rev_status == "submitted" and r.phase == "implementation" and r.submitted_head_sha == head
                             and r.rev_owner_member == owner_member
                             and workspace_id is not None and r.rev_workspace == workspace_id and r.rev_lease == lease_hash)
                # An open review counts only through the watch that also decides the checks of this head.
                if watch is not None and r.watch_id == watch.id and submitted:
                    opened.append(r)
            elif (r.review_status == "consumed" and r.review_verdict == "accepted" and r.settled_by is not None
                    and r.phase == "implementation" and r.rev_status == "completed" and r.completed_at is not None
                    and r.submitted_head_sha == head):
                settled.append(r)
        return settled, opened, blocking

    chosen = {}
    for item, scope, _ in verifying:
        head = heads[item.id]
        required, watch, actions_only = watch_for(item, scope, head) if head else ((), None, False)
        review = latest_review(item, head) if head else None
        settled, opened, blocking = (revision_reviews(item, head, watch) if head and item.active_scope_revision > 0
                                     else ([], [], []))
        chosen[item.id] = (head, required, watch, review, settled, opened, blocking, actions_only)
    member_ids = {value for _, _, watch, review, settled, opened, blocking, _ in chosen.values()
                  for value in (watch.reviewer_member_id if watch else None, review.reviewer_member_id if review else None,
                                *(r.reviewer_member_id for r in settled), *(r.reviewer_member_id for r in opened),
                                *(r.reviewer_member_id for r in blocking))
                  if value is not None}
    members, latest, registered = {}, {}, defaultdict(int)
    if member_ids:
        for row in (await db.execute(select(MailTeamMember.id, MailTeamMember.team_preset_id, AgentTeamSlot.id.label("slot_id"),
                AgentTeamSlot.preset_id, AgentTeamSlot.enabled, AgentTeamSlot.role, AgentTeamSlot.display_name)
                .join(AgentTeamSlot, AgentTeamSlot.id == MailTeamMember.team_slot_id)
                .where(MailTeamMember.id.in_(member_ids)))).all():
            members[row.id] = row
        slot_ids = {row.slot_id for row in members.values()}
        if slot_ids:
            for row in (await db.execute(select(MailTeamMember.team_slot_id, MailTeamMember.team_preset_id, MailTeamMember.id,
                    MailTeamMember.updated_at).where(MailTeamMember.team_slot_id.in_(slot_ids)))).all():
                registered[(row.team_slot_id, row.team_preset_id)] += 1
                if row.team_slot_id not in latest or (row.updated_at, row.id) > latest[row.team_slot_id][0]:
                    latest[row.team_slot_id] = ((row.updated_at, row.id), row.id)

    def watch_ok(member_id, item, scope) -> bool:
        """The watch service's rule for a reviewer: a registered member of an enabled slot of this team, not the owner's,
        and the only registered member of that slot in the team (what both disposition services need)."""
        member = members.get(member_id)
        return bool(member is not None and member.team_preset_id == scope.preset_id and member.preset_id == scope.preset_id
                    and member.enabled and member.slot_id != item.owner_slot_id
                    and registered[(member.slot_id, scope.preset_id)] == 1
                    and latest.get(member.slot_id, (None, None))[1] == member_id)

    def eligible(member_id, item, scope, team) -> bool:
        """The acceptance gate's rule for a verifier: also the verifier role, and not the team's Leader."""
        member = members.get(member_id)
        roles = DEFAULT_HEAD_VERIFIER_ROLES if scope.verifier_roles is None else scope.verifier_roles
        return bool(member is not None and member.team_preset_id == scope.preset_id and member.preset_id == scope.preset_id
                    and member.enabled and _role(member.role) in roles and member.slot_id != item.owner_slot_id
                    and member.slot_id != team.leader_slot_id and latest.get(member.slot_id, (None, None))[1] == member_id)

    def settler_ok(member_id, item, scope, team) -> bool:
        """A reviewer the Leader can settle for: eligible by the gate and by the watch rule."""
        return eligible(member_id, item, scope, team) and watch_ok(member_id, item, scope)

    def settle_requirements(item, scope, team, actions_only) -> bool:
        """The stored requirements of settle_accepted_revision that do not depend on the reviewer."""
        workspace = leases.get(item.id)
        owner_member = slot_members.get(item.owner_slot_id)
        leader_member = slot_members.get(team.leader_slot_id)
        return bool(workspace is not None and workspace[2] == scope.id and workspace[3] and actions_only
                    and item.id not in paused and owner_member is not None and leader_member is not None
                    and leader_member[1] and leader_member[2] == team.id and owner_member[0] != leader_member[0])

    fresh = timedelta(seconds=max(120, 2 * settings.github_dispatch_interval_seconds))
    result = {}
    for item, scope, team in verifying:
        head, required, watch, review, settled, opened, blocking, actions_only = chosen[item.id]
        bound = watch.reviewer_member_id if watch else None
        bound_current = bound is not None and settler_ok(bound, item, scope, team)
        usable = watch is not None and isinstance(watch.checks, list)
        gate = lambda r: (r.reviewer_member_id, eligible(r.reviewer_member_id, item, scope, team))  # noqa: E731
        strict = lambda r: (r.reviewer_member_id, settler_ok(r.reviewer_member_id, item, scope, team))  # noqa: E731
        # Only the bound reviewer can dispose of a negative review of the compatible watch: the reviewer withdraws it or the
        # Leader ends the revision, and both need the review's own reviewer to be the watch's reviewer.
        opened_ids = {r.review_id for r in opened}
        disposable = [r for r in blocking if r.review_id in opened_ids and r.reviewer_member_id == bound
                      and bound is not None and watch_ok(bound, item, scope)]
        stuck = [r for r in blocking if r not in disposable]
        negative_state = None
        if stuck and not disposable:
            negative_state = "reviewer_unbound" if all(watch_ok(r.reviewer_member_id, item, scope) for r in stuck) else "unresolvable"
        result[item.id] = VerifyingFacts(
            head=head, checks=tuple(watch.checks) if usable else None, required=required,
            observed_at=watch.observed_at if usable else None,
            unreadable=bool(head and item.checks_unavailable_since is not None and item.checks_unavailable_head_sha == head),
            bound_member_id=bound, bound_current=bound_current,
            bound_name=members[bound].display_name if bound_current else None,
            changes_requested=bool((review is not None and review.verdict == "changes_required") or disposable),
            head_accepted=(gate(review),) if review is not None and review.verdict == "accepted" else (),
            head_declined=bool(review is not None and review.verdict != "accepted"),
            settled=tuple(gate(r) for r in settled),
            open_accepted=tuple(strict(r) for r in opened if r.review_verdict == "accepted"),
            blocking_negative_review=bool(blocking),
            negative_state=negative_state,
            settle_ok=settle_requirements(item, scope, team, actions_only),
            draft=bool(item.pr_number is not None and item.status_note == _DRAFT_NOTE.format(number=item.pr_number)
                       and item.updated_at is not None and now - item.updated_at <= fresh),
        )
    return result
