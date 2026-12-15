"""Integration-build design verdicts and their campaign follow-up evidence."""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from secrets import token_hex

import httpx
from sqlalchemy import select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import (
    AgentTeamPreset,
    AgentTeamSlot,
    Campaign,
    CampaignDesignDeliveryAcceptance,
    CampaignDesignFinding,
    CampaignDesignReview,
    GithubWorkItem,
    MailAgentSession,
    MailTeamMember,
    TeamGithubScope,
)
from app.models.schemas import (
    DEFAULT_HEAD_VERIFIER_ROLES,
    CampaignDesignVerdict,
    GithubDesignReviewSettings,
)
from app.services import campaign_record_service as campaigns
from app.services import factory_audit_service as audit
from app.services.github_app_auth_service import (
    GithubAppAuthError,
    github_app_auth_service,
)
from app.services.github_approval_service import (
    GithubApprovalError,
    github_approval_service,
    reviewer_role_matches,
)
from app.services.github_client import GithubClient, GithubClientResponseError
from app.services.github_coordination_service import hold_code
from app.services.github_rate_limit_service import GithubRateLimited

logger = logging.getLogger(__name__)
_SHA = re.compile(r"[0-9a-f]{40}")
_REMOTE_ERRORS = (httpx.HTTPError, GithubClientResponseError, GithubAppAuthError, GithubRateLimited)
_DEFAULT_ROLES = (*DEFAULT_HEAD_VERIFIER_ROLES, "design-verifier")


class DesignReviewError(ValueError):
    def __init__(self, code: str, status: int = 409):
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class Feature:
    issue_number: int
    digest: str
    reference: dict
    deliveries: list[dict]
    ready: bool


@dataclass(frozen=True)
class ScopeObservation:
    campaign_id: int
    selector: str
    scope_key: str
    owner: str
    repo: str
    integration_ref: str
    preview: dict
    issue_numbers: frozenset[int]
    auth_mode: str
    installation_id: int | None
    closed_issue_numbers: frozenset[int] = frozenset()


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _settings(scope: TeamGithubScope) -> dict:
    settings = GithubDesignReviewSettings.model_validate(scope.design_review or {})
    return settings.model_dump(include={"preview_command", "seed_command", "viewports"}, mode="json")


def _integration_ref(scope: TeamGithubScope) -> str:
    return scope.base_ref.removeprefix("origin/")


async def _scope_context(
    db: AsyncSession, scope_id: int,
) -> tuple[TeamGithubScope, Campaign, str] | None:
    if hold_code():
        return None
    scope = await db.get(TeamGithubScope, scope_id, populate_existing=True)
    if scope is None or not scope.enabled:
        return None
    team = await db.get(AgentTeamPreset, scope.preset_id, populate_existing=True)
    if team is None or team.dispatch_paused:
        return None
    campaign = await campaigns.current(db, scope.preset_id)
    scope_key = await audit.current_context_key(db, "scope", scope_id)
    if campaign is None or scope_key is None:
        return None
    return scope, campaign, scope_key


def _snapshot_scope(scope: TeamGithubScope, campaign: Campaign, scope_key: str) -> ScopeObservation:
    return ScopeObservation(campaign.id, campaign.selector, scope_key, scope.repo_owner, scope.repo_name,
                            _integration_ref(scope), _settings(scope), frozenset(),
                            scope.github_auth_mode, scope.github_app_installation_id)


async def _observe_scope(
    db: AsyncSession, scope: TeamGithubScope, campaign: Campaign, scope_key: str, client: GithubClient,
) -> ScopeObservation | None:
    observed = _snapshot_scope(scope, campaign, scope_key)
    membership = await campaigns.members(db, campaign, client)
    full_repo = f"{observed.owner}/{observed.repo}"
    if membership.unavailable or not any(row.repo == full_repo and row.complete for row in membership.repositories):
        return None
    members = [row for row in membership.members if row.repo == full_repo]
    return replace(observed, issue_numbers=frozenset(row.issue_number for row in members),
                   closed_issue_numbers=frozenset(row.issue_number for row in members if row.state == "closed"))


def _reference(item: GithubWorkItem) -> dict | None:
    ref = item.design_reference
    if not isinstance(ref, dict):
        return None
    kind, value = ref.get("kind"), ref.get("value")
    number, url = ref.get("source_issue_number"), ref.get("source_issue_url")
    if (kind not in {"url", "text"} or not isinstance(value, str) or not value
            or type(number) is not int or number < 1 or not isinstance(url, str)):
        return None
    return {"kind": kind, "value": value, "source_issue_number": number, "source_issue_url": url}


@dataclass(frozen=True)
class ScopeFeatures:
    by_issue: dict[int, Feature] | None
    legacy_closed: tuple[int, ...] = ()


async def _features(
    db: AsyncSession, scope_id: int, observation: ScopeObservation, *, allow_no_recorded_references: bool = False,
) -> ScopeFeatures:
    items = (await db.scalars(select(GithubWorkItem).where(
        GithubWorkItem.scope_id == scope_id, GithubWorkItem.milestone_replaced_at.is_(None),
        GithubWorkItem.issue_number.in_(observation.issue_numbers),
    ).order_by(GithubWorkItem.issue_number, GithubWorkItem.id).execution_options(populate_existing=True))).all()
    legacy = {item.issue_number for item in items if item.issue_number in observation.closed_issue_numbers
              and not item.design_reference_observed and item.design_reference is None}
    legacy_closed = tuple(sorted(legacy))
    if allow_no_recorded_references and not any(item.design_reference is not None for item in items):
        return ScopeFeatures({}, legacy_closed)
    groups: dict[int, list[tuple[GithubWorkItem, dict]]] = defaultdict(list)
    for item in items:
        if not item.design_reference_observed:
            # Admission only observes open issues. A closed legacy member with no reference cannot recover here.
            if item.design_reference is None and item.issue_number in legacy:
                continue
            return ScopeFeatures(None, legacy_closed)
        if item.design_reference is not None:
            reference = _reference(item)
            if reference is None:
                return ScopeFeatures(None, legacy_closed)
            groups[reference["source_issue_number"]].append((item, reference))

    features = {}
    for number, group in groups.items():
        reference = group[0][1]
        if any(other != reference for _, other in group):
            return ScopeFeatures(None, legacy_closed)
        ready = all(item.dispatch_status == "merged" and item.pr_number is not None for item, _ in group)
        deliveries = [
            {"work_item_id": item.id, "issue_number": item.issue_number, "pr_number": item.pr_number,
             "head_sha": item.last_verified_sha, "owner_slot_id": item.owner_slot_id}
            for item, _ in group
        ]
        identity = [reference, deliveries, observation.integration_ref, observation.preview]
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        features[number] = Feature(number, digest, reference, deliveries, ready)
    return ScopeFeatures(features, legacy_closed)


async def _lock_scope(db: AsyncSession, scope_id: int, observed: ScopeObservation) -> TeamGithubScope:
    # Reserve the campaign before the scope, matching the design delivery acceptance lock order.
    campaign_id = await db.scalar(update(Campaign).where(
        Campaign.id == observed.campaign_id, Campaign.selector == observed.selector,
        Campaign.status.in_(campaigns.OPEN_STATUSES),
    ).values(selector=Campaign.selector).returning(Campaign.id).execution_options(synchronize_session=False))
    if campaign_id is None:
        raise DesignReviewError("design_review_context_changed")
    locked = await db.scalar(update(TeamGithubScope).where(
        TeamGithubScope.id == scope_id, TeamGithubScope.enabled.is_(True),
    ).values(updated_at=TeamGithubScope.updated_at).returning(TeamGithubScope.id)
      .execution_options(synchronize_session=False))
    context = await _scope_context(db, scope_id) if locked == scope_id else None
    if context is not None:
        scope, campaign, scope_key = context
        identity = (campaign.id, scope_key, scope.repo_owner, scope.repo_name, _integration_ref(scope),
                    _settings(scope), scope.github_auth_mode, scope.github_app_installation_id)
        if identity == (observed.campaign_id, observed.scope_key, observed.owner, observed.repo,
                        observed.integration_ref, observed.preview, observed.auth_mode, observed.installation_id):
            return scope
    raise DesignReviewError("design_review_context_changed")


async def observe_features(db: AsyncSession, scope_id: int, client: GithubClient) -> dict[int, Feature] | None:
    """Read live feature identity and readiness without changing reviews or publishing issues."""
    context = await _scope_context(db, scope_id)
    if context is None:
        return None
    scope, campaign, scope_key = context
    observed = await _observe_scope(db, scope, campaign, scope_key, client)
    return (await _features(db, scope_id, observed)).by_issue if observed is not None else None


async def reconcile_scope(db: AsyncSession, scope_id: int, client: GithubClient) -> None:
    """Open durable reviews and publish their pending follow-ups during the repository poll."""
    context = await _scope_context(db, scope_id)
    if context is None:
        return
    scope, campaign, scope_key = context
    has_design = await db.scalar(select(GithubWorkItem.id).where(
        GithubWorkItem.scope_id == scope_id, GithubWorkItem.design_reference_observed.is_(True),
        GithubWorkItem.design_reference.is_not(None), GithubWorkItem.milestone_replaced_at.is_(None),
    ).limit(1))
    if has_design is None:
        return
    observed = await _observe_scope(db, scope, campaign, scope_key, client)
    if observed is None:
        return
    await db.commit()
    async with db.begin():
        await _lock_scope(db, scope_id, observed)
        features = (await _features(db, scope_id, observed)).by_issue
        existing = set(await db.scalars(select(CampaignDesignReview.feature_digest).where(
            CampaignDesignReview.campaign_id == campaign.id, CampaignDesignReview.scope_context_key == scope_key,
        )))
        for feature in (features or {}).values():
            if not feature.ready or feature.digest in existing:
                continue
            db.add(CampaignDesignReview(
                campaign_id=campaign.id, scope_id=scope_id, scope_context_key=scope_key,
                repo_owner=observed.owner, repo_name=observed.repo, source_issue_number=feature.issue_number,
                feature_digest=feature.digest, reference=feature.reference, deliveries=feature.deliveries,
                integration_ref=observed.integration_ref, preview=observed.preview,
            ))
    await _publish_followups(db, scope_id, observed, client)


async def _reviewer(
    db: AsyncSession, session: MailAgentSession, scope: TeamGithubScope, owner_slots: set[int],
) -> bool:
    if session.team_slot_id is None or session.team_preset_id != scope.preset_id:
        return False
    binding = (session.member_id, session.team_slot_id, session.team_preset_id, session.capability_token_hash,
               session.bound_pane_pid, session.bound_pane_proc_start)
    current = (await db.execute(select(
        MailAgentSession.member_id, MailAgentSession.team_slot_id, MailAgentSession.team_preset_id,
        MailAgentSession.capability_token_hash, MailAgentSession.bound_pane_pid, MailAgentSession.bound_pane_proc_start,
    ).where(MailAgentSession.id == session.id, MailAgentSession.closed_at.is_(None),
            MailAgentSession.mailbox_status != "offline"))).one_or_none()
    if current is None or tuple(current) != binding:
        return False
    roles = _DEFAULT_ROLES if scope.verifier_roles is None else scope.verifier_roles
    slot_id = await db.scalar(select(AgentTeamSlot.id).join(
        AgentTeamPreset, AgentTeamPreset.id == AgentTeamSlot.preset_id,
    ).where(
        AgentTeamSlot.id == session.team_slot_id, AgentTeamSlot.preset_id == scope.preset_id,
        AgentTeamSlot.enabled.is_(True), reviewer_role_matches(roles),
        AgentTeamPreset.leader_slot_id.is_distinct_from(AgentTeamSlot.id),
    ))
    if slot_id is None or slot_id in owner_slots:
        return False
    member = (await db.execute(select(MailTeamMember.id, MailTeamMember.participant_kind).where(
        MailTeamMember.team_slot_id == slot_id, MailTeamMember.team_preset_id == scope.preset_id,
    ).order_by(MailTeamMember.updated_at.desc(), MailTeamMember.id.desc()).limit(1))).one_or_none()
    return member is not None and (member.id, member.participant_kind) == (session.member_id, "team_slot")


def _owners(review: CampaignDesignReview) -> set[int]:
    return {entry["owner_slot_id"] for entry in review.deliveries if entry["owner_slot_id"] is not None}


async def _integration_head(scope: TeamGithubScope, ref: str, client: GithubClient) -> str:
    try:
        token = await github_approval_service.github_read_token(scope)
        result = await client.get_ref(scope.repo_owner, scope.repo_name, ref, token=token)
    except (*_REMOTE_ERRORS, GithubApprovalError):
        raise DesignReviewError("design_integration_head_unavailable") from None
    ref_object = result.get("object") if isinstance(result, dict) else None
    sha = ref_object.get("sha") if isinstance(ref_object, dict) else None
    if (not isinstance(result, dict) or result.get("ref") != f"refs/heads/{ref}"
            or not isinstance(ref_object, dict) or ref_object.get("type") != "commit"
            or not isinstance(sha, str) or not _SHA.fullmatch(sha)):
        raise DesignReviewError("design_integration_head_unavailable")
    return sha


def _review_data(review: CampaignDesignReview) -> dict:
    return {key: getattr(review, key) for key in (
        "id", "campaign_id", "repo_owner", "repo_name", "source_issue_number", "reference",
        "deliveries", "feature_digest", "integration_ref", "preview", "opened_at", "verdict", "reviewed_head_sha",
        "reviewer_member_id", "reviewed_at", "run_notes", "evidence",
    )}


def _finding_data(finding: CampaignDesignFinding) -> dict:
    return {key: getattr(finding, key) for key in (
        "id", "review_id", "element", "kind", "severity", "detail", "publication", "followup_issue_number",
        "followup_issue_url", "accepted_at", "accepted_by", "acceptance_reason",
    )}


async def review_evidence(
    db: AsyncSession, campaign_id: int, *, generations: set[tuple[int, str, str]] | None = None,
) -> list[dict]:
    """Durable evidence for campaign finish consumers, including earlier decisions and their findings."""
    query = select(CampaignDesignReview).where(
        CampaignDesignReview.campaign_id == campaign_id,
    )
    if generations is not None:
        if not generations:
            return []
        query = query.where(tuple_(CampaignDesignReview.scope_id, CampaignDesignReview.scope_context_key,
                                   CampaignDesignReview.feature_digest).in_(generations))
    reviews = (await db.scalars(query.order_by(CampaignDesignReview.id).execution_options(populate_existing=True))).all()
    if not reviews:
        return []
    findings = (await db.scalars(select(CampaignDesignFinding).where(
        CampaignDesignFinding.review_id.in_([review.id for review in reviews]),
    ).order_by(CampaignDesignFinding.position).execution_options(populate_existing=True))).all()
    by_review = defaultdict(list)
    for finding in findings:
        by_review[finding.review_id].append(_finding_data(finding))
    return [_review_data(review) | {"findings": by_review[review.id]} for review in reviews]


def _finish_blocker(repo: str, source_issue_number: int | None, reason: str, finding: dict | None = None) -> dict:
    return {"repo": repo, "source_issue_number": source_issue_number, "reason": reason, "finding": finding}


def _has_verdict_evidence(review: dict) -> bool:
    verdict = review["verdict"]
    if not review["evidence"] or not _SHA.fullmatch(review["reviewed_head_sha"] or ""):
        return False
    if verdict == "matches":
        return not review["findings"]
    return verdict in {"differs", "missing"} and any(finding["kind"] == verdict for finding in review["findings"])


@dataclass(frozen=True)
class FinishDesignState:
    blockers: list[dict]
    reviews: list[dict]
    notes: list[dict]

    def snapshot_evidence(self) -> list[dict]:
        fields = ("id", "repo_owner", "repo_name", "source_issue_number", "verdict",
                  "reviewed_head_sha", "evidence", "findings")
        return [{field: review[field] for field in fields} for review in self.reviews]


async def finish_design_state(
    db: AsyncSession, campaign: Campaign, membership: campaigns.CampaignMembership,
) -> FinishDesignState:
    """Select only the current feature generations from the existing membership observation."""
    numbers_by_repo: dict[str, set[int]] = defaultdict(set)
    closed_by_repo: dict[str, set[int]] = defaultdict(set)
    for member in membership.members:
        repository = member.repo.casefold()
        numbers_by_repo[repository].add(member.issue_number)
        if member.state == "closed":
            closed_by_repo[repository].add(member.issue_number)
    scopes = (await db.scalars(select(TeamGithubScope).where(
        TeamGithubScope.preset_id == campaign.preset_id,
    ).order_by(TeamGithubScope.id).execution_options(populate_existing=True))).all()
    blockers: list[dict] = []
    ready: dict[tuple[str, str], Feature] = {}
    generations: set[tuple[int, str, str]] = set()
    undelivered: dict[tuple[str, str], tuple[int, str, Feature]] = {}
    legacy_notes: list[dict] = []
    for scope in scopes:
        repo = f"{scope.repo_owner}/{scope.repo_name}"
        repository = repo.casefold()
        numbers = numbers_by_repo.get(repository)
        if not numbers:
            continue
        scope_key = await audit.current_context_key(db, "scope", scope.id)
        observed = replace(_snapshot_scope(scope, campaign, scope_key or ""), issue_numbers=frozenset(numbers),
                           closed_issue_numbers=frozenset(closed_by_repo[repository]))
        assessment = await _features(db, scope.id, observed, allow_no_recorded_references=True)
        features = assessment.by_issue
        legacy_notes.extend(_design_note(repo, number, "closed_without_reference") for number in assessment.legacy_closed)
        if features is None or (features and scope_key is None):
            blockers.append(_finish_blocker(repo, None, "design_evidence_unavailable"))
            continue
        for feature in (features or {}).values():
            assert scope_key is not None
            if not feature.ready:
                undelivered[scope_key, feature.digest] = (scope.id, repo, feature)
                continue
            ready[repo, feature.digest] = feature
            generations.add((scope.id, scope_key, feature.digest))

    reviews = [row for row in await review_evidence(db, campaign.id, generations=generations)
               if _has_verdict_evidence(row)]
    recorded = {(f"{row['repo_owner']}/{row['repo_name']}".casefold(), row["feature_digest"]) for row in reviews}
    blockers.extend(_finish_blocker(repo, feature.issue_number, "design_verdict_required")
                    for (repo, digest), feature in ready.items() if (repo.casefold(), digest) not in recorded)
    notes = legacy_notes if blockers or ready or undelivered else []
    if undelivered:
        accepts = (await db.scalars(select(CampaignDesignDeliveryAcceptance).where(
            CampaignDesignDeliveryAcceptance.campaign_id == campaign.id,
            tuple_(CampaignDesignDeliveryAcceptance.scope_context_key,
                   CampaignDesignDeliveryAcceptance.feature_digest).in_(list(undelivered)),
        ))).all()
        acceptance_by_generation = {(row.scope_context_key, row.feature_digest): row.reason for row in accepts}
        for generation, (scope_id, repo, feature) in undelivered.items():
            reason = acceptance_by_generation.get(generation)
            if reason:
                notes.append(_design_note(repo, feature.issue_number, "delivery_accepted", reason))
            else:
                blockers.append(_finish_blocker(repo, feature.issue_number, "design_delivery_pending") | {
                    "delivery": {"scope_id": scope_id, "source_issue_number": feature.issue_number,
                                 "feature_digest": feature.digest},
                })
    return FinishDesignState(blockers, reviews, notes)


def _design_note(repo: str, issue_number: int, kind: str, acceptance_reason: str | None = None) -> dict:
    return {"repo": repo, "issue_number": issue_number, "kind": kind, "acceptance_reason": acceptance_reason}


async def finish_design_blockers(
    state: FinishDesignState, membership: campaigns.CampaignMembership, client: GithubClient,
) -> list[dict]:
    """An unaccepted finding clears only on positive evidence its linked issue is closed."""
    blockers = list(state.blockers)
    issue_states = {(member.repo.casefold(), member.issue_number): member.state for member in membership.members}
    for review in state.reviews:
        owner, repository = review["repo_owner"], review["repo_name"]
        repo = f"{owner}/{repository}"
        for finding in review["findings"]:
            if finding["accepted_at"] is not None:
                continue
            number = finding["followup_issue_number"]
            if finding["publication"] != "linked" or type(number) is not int or number < 1:
                reason = "design_followup_unlinked"
            else:
                key = (repo.casefold(), number)
                if key not in issue_states:
                    try:
                        issue = await client.get_issue(owner, repository, number)
                    except _REMOTE_ERRORS:
                        issue = None
                    issue_states[key] = (issue or {}).get("state", "unknown")
                status = issue_states[key]
                if status == "closed":
                    continue
                reason = "design_followup_open" if status == "open" else "design_followup_unavailable"
            blockers.append(_finish_blocker(repo, review["source_issue_number"], reason, finding))
    return blockers


async def list_reviews(db: AsyncSession, session: MailAgentSession) -> list[dict]:
    if session.team_preset_id is None:
        raise DesignReviewError("design_reviewer_required", 403)
    campaign = await campaigns.current(db, session.team_preset_id)
    if campaign is None:
        return []
    entries = (await db.scalars(select(CampaignDesignReview).where(
        CampaignDesignReview.campaign_id == campaign.id,
    ).order_by(CampaignDesignReview.id.desc()))).all()
    result = []
    seen = set()
    for review in entries:
        identity = (review.scope_context_key, review.source_issue_number)
        if identity in seen:
            continue
        seen.add(identity)
        context = await _scope_context(db, review.scope_id)
        if context is None:
            continue
        scope, live_campaign, scope_key = context
        if (live_campaign.id, scope_key) == (campaign.id, review.scope_context_key) and await _reviewer(
            db, session, scope, _owners(review),
        ):
            result.append(_review_data(review))
    return result


async def record_verdict(
    db: AsyncSession, review_id: int, session: MailAgentSession, request: CampaignDesignVerdict, client: GithubClient,
) -> dict:
    review = await db.get(CampaignDesignReview, review_id, populate_existing=True) if 0 < review_id < 2**63 else None
    if review is None:
        raise DesignReviewError("design_review_not_found", 404)
    context = await _scope_context(db, review.scope_id)
    if context is None:
        raise DesignReviewError("design_review_context_changed")
    scope, campaign, scope_key = context
    if not await _reviewer(db, session, scope, _owners(review)):
        raise DesignReviewError("design_reviewer_required", 403)
    if (campaign.id, scope_key) != (review.campaign_id, review.scope_context_key):
        raise DesignReviewError("design_review_context_changed")
    expected = set(review.preview["viewports"])
    supplied = {evidence.viewport for evidence in request.evidence if evidence.viewport is not None}
    if expected != supplied:
        raise DesignReviewError("design_evidence_viewports_mismatch", 422)
    if await _same_verdict(db, review, session.member_id, request):
        return _review_data(review)
    if review.verdict is not None:
        raise DesignReviewError("design_verdict_already_recorded")
    observation = await _observe_scope(db, scope, campaign, scope_key, client)
    if observation is None:
        raise DesignReviewError("design_membership_unavailable")
    if request.head_sha != await _integration_head(scope, observation.integration_ref, client):
        raise DesignReviewError("design_integration_head_changed")
    await db.commit()
    async with db.begin():
        scope = await _lock_scope(db, review.scope_id, observation)
        features = (await _features(db, scope.id, observation)).by_issue
        feature = (features or {}).get(review.source_issue_number)
        if feature is None or not feature.ready or feature.digest != review.feature_digest:
            raise DesignReviewError("design_review_context_changed")
        if not await _reviewer(db, session, scope, _owners(review)):
            raise DesignReviewError("design_reviewer_required", 403)
        await db.refresh(review)
        if review.verdict is not None:
            if await _same_verdict(db, review, session.member_id, request):
                return _review_data(review)
            raise DesignReviewError("design_verdict_already_recorded")
        review.verdict = request.verdict
        review.reviewed_head_sha = request.head_sha
        review.reviewer_member_id = session.member_id
        review.reviewed_at = _now()
        review.run_notes = request.run_notes
        review.evidence = [entry.model_dump(mode="json") for entry in request.evidence]
        for position, finding in enumerate(request.findings):
            db.add(CampaignDesignFinding(
                review_id=review.id, position=position, marker=f"<!-- synth-city:design-finding:{token_hex(24)} -->",
                **finding.model_dump(),
            ))
    return _review_data(review)


async def _same_verdict(
    db: AsyncSession, review: CampaignDesignReview, member_id: int, request: CampaignDesignVerdict,
) -> bool:
    if (review.reviewer_member_id, review.verdict, review.reviewed_head_sha, review.run_notes, review.evidence) != (
        member_id, request.verdict, request.head_sha, request.run_notes,
        [entry.model_dump(mode="json") for entry in request.evidence],
    ):
        return False
    findings = (await db.scalars(select(CampaignDesignFinding).where(
        CampaignDesignFinding.review_id == review.id,
    ).order_by(CampaignDesignFinding.position))).all()
    keys = ("element", "kind", "severity", "detail")
    return [{key: getattr(row, key) for key in keys} for row in findings] == [
        entry.model_dump() for entry in request.findings
    ]


async def accept_finding(db: AsyncSession, finding_id: int, reason: str, actor: dict) -> dict:
    if actor.get("actor_kind") != "operator" or actor.get("via") == "mail_tool":
        raise DesignReviewError("design_acceptance_director_required", 403)
    if not reason.strip():
        raise DesignReviewError("design_acceptance_reason_required", 422)
    finding = await db.get(CampaignDesignFinding, finding_id, populate_existing=True) if 0 < finding_id < 2**63 else None
    if finding is None:
        raise DesignReviewError("design_finding_not_found", 404)
    review = await db.get(CampaignDesignReview, finding.review_id)
    if review is None:
        raise DesignReviewError("design_review_context_changed")
    context = await _scope_context(db, review.scope_id)
    if context is None:
        raise DesignReviewError("design_review_context_changed")
    scope, campaign, scope_key = context
    if (campaign.id, scope_key) != (review.campaign_id, review.scope_context_key):
        raise DesignReviewError("design_review_context_changed")
    await _lock_scope(db, scope.id, _snapshot_scope(scope, campaign, scope_key))
    accepted_id = await db.scalar(update(CampaignDesignFinding).where(
        CampaignDesignFinding.id == finding_id, CampaignDesignFinding.accepted_at.is_(None),
    ).values(accepted_at=_now(), accepted_by=actor["actor_reference"], acceptance_reason=reason)
      .returning(CampaignDesignFinding.id).execution_options(synchronize_session=False))
    await db.refresh(finding)
    if accepted_id is None and (finding.accepted_by, finding.acceptance_reason) != (actor["actor_reference"], reason):
        raise DesignReviewError("design_finding_already_accepted")
    await db.commit()
    return _finding_data(finding)


async def accept_delivery(
    db: AsyncSession, campaign_id: int, scope_id: int, issue_number: int, feature_digest: str,
    reason: str, actor: dict, client: GithubClient,
) -> dict:
    if actor.get("actor_kind") != "operator" or actor.get("via") == "mail_tool":
        raise DesignReviewError("design_acceptance_director_required", 403)
    reason = reason.strip()
    if not reason:
        raise DesignReviewError("design_acceptance_reason_required", 422)
    context = await _scope_context(db, scope_id) if 0 < scope_id < 2**63 else None
    if context is None:
        raise DesignReviewError("design_review_context_changed")
    scope, campaign, scope_key = context
    if campaign.id != campaign_id or campaign.status != "active":
        raise DesignReviewError("design_review_context_changed")
    observed = await _observe_scope(db, scope, campaign, scope_key, client)
    if observed is None:
        raise DesignReviewError("design_membership_unavailable")

    await db.commit()
    async with db.begin():
        # Serialize with Finish so that a decision cannot arrive after the evidence is frozen.
        active = await db.scalar(update(Campaign).where(
            Campaign.id == campaign_id, Campaign.status == "active",
        ).values(status=Campaign.status).returning(Campaign.id).execution_options(synchronize_session=False))
        if active is None:
            raise DesignReviewError("design_review_context_changed")
        await _lock_scope(db, scope_id, observed)
        features = (await _features(db, scope_id, observed)).by_issue
        feature = (features or {}).get(issue_number)
        if feature is None or feature.ready or feature.digest != feature_digest:
            raise DesignReviewError("design_review_context_changed")
        existing = await db.get(CampaignDesignDeliveryAcceptance, (campaign_id, scope_key, feature_digest),
                                populate_existing=True)
        if existing is None:
            db.add(CampaignDesignDeliveryAcceptance(
                campaign_id=campaign_id, scope_context_key=scope_key, feature_digest=feature_digest,
                accepted_at=_now(), accepted_by=actor["actor_reference"], reason=reason,
            ))
        elif (existing.accepted_by, existing.reason) != (actor["actor_reference"], reason):
            raise DesignReviewError("design_delivery_already_accepted")
    return _design_note(f"{observed.owner}/{observed.repo}", issue_number, "delivery_accepted", reason)


async def _destination(
    client: GithubClient, owner: str, repo: str, selector: str,
) -> tuple[list[str], int | None, list[dict]]:
    selection = campaigns.parse_selector(selector)
    if selection.kind == "label":
        return [selection.value], None, await client.list_label_issues(owner, repo, selection.value)
    milestones = [row for row in await client.list_milestones(owner, repo) if row["title"] == selection.value]
    if len(milestones) != 1:
        raise DesignReviewError("design_followup_milestone_unavailable")
    milestone = milestones[0]["number"]
    return [], milestone, await client.list_milestone_issues(owner, repo, milestone)


def _issue_matches(issue: dict, owner: str, repo: str, marker: str) -> bool:
    number, body = issue.get("number"), issue.get("body")
    return (type(number) is int and number > 0
            and issue.get("html_url") == f"https://github.com/{owner}/{repo}/issues/{number}"
            and isinstance(body, str) and body.partition("\n")[0] == marker)


async def _recover_followup(
    db: AsyncSession, client: GithubClient, observed: ScopeObservation, finding: CampaignDesignFinding,
    opened_at: datetime, historical: dict[tuple[int | None, str | None], list[dict]],
    recent: dict[datetime, list[dict]],
) -> None:
    """Reconcile a lost acknowledgment using only reads and the exact publication marker."""
    owner, repo = observed.owner, observed.repo
    destination = finding.publication_destination or {}
    milestone, label = destination.get("milestone"), destination.get("label")
    key = (milestone, label)
    if key not in historical:
        try:
            if milestone is not None:
                historical[key] = await client.list_milestone_issues(owner, repo, milestone)
            elif label is not None:
                historical[key] = await client.list_label_issues(owner, repo, label)
            else:
                historical[key] = []
        except _REMOTE_ERRORS:
            historical[key] = []
    matches = [issue for issue in historical[key] if _issue_matches(issue, owner, repo, finding.marker)]
    if not matches:
        # A legacy row has no destination, and GitHub can rename or move a destination after publication.
        # Include the opening second because the API's cutoff uses whole seconds and is exclusive.
        since = opened_at - timedelta(seconds=1)
        if since not in recent:
            try:
                token = None
                if observed.auth_mode == "app":
                    if observed.installation_id is None:
                        raise GithubClientResponseError("GitHub App repository installation was unavailable")
                    token = await github_app_auth_service.mint_repository_token(
                        observed.installation_id, owner, repo, purpose="campaign_issue_recovery",
                        cache_subject="campaign_design_followup",
                    )
                recent[since] = await client.list_issues_updated_since(owner, repo, since, token=token)
            except _REMOTE_ERRORS as error:
                logger.warning("design_followup_recovery_unavailable finding_id=%s error_type=%s",
                               finding.id, type(error).__name__)
                recent[since] = []
        matches = [issue for issue in recent[since] if _issue_matches(issue, owner, repo, finding.marker)]
    if len(matches) == 1:
        await _link_issue(db, finding, matches[0])


async def _publish_followups(
    db: AsyncSession, scope_id: int, observed: ScopeObservation, client: GithubClient,
) -> None:
    outstanding = (await db.execute(select(
        CampaignDesignFinding, CampaignDesignReview.source_issue_number, CampaignDesignReview.opened_at,
    )
        .join(CampaignDesignReview).where(
            CampaignDesignReview.campaign_id == observed.campaign_id,
            CampaignDesignReview.scope_context_key == observed.scope_key,
            CampaignDesignFinding.publication != "linked",
            (CampaignDesignFinding.accepted_at.is_(None) | (CampaignDesignFinding.publication == "uncertain")),
        ).order_by(CampaignDesignFinding.id))).all()
    historical: dict[tuple[int | None, str | None], list[dict]] = {}
    recent: dict[datetime, list[dict]] = {}
    destination = None
    for finding, source, opened_at in outstanding:
        if finding.publication == "uncertain":
            await _recover_followup(db, client, observed, finding, opened_at, historical, recent)
            continue
        if destination is None:
            destination = await _destination(client, observed.owner, observed.repo, observed.selector)
        labels, milestone, issues = destination
        matches = [issue for issue in issues if _issue_matches(issue, observed.owner, observed.repo, finding.marker)]
        if len(matches) == 1:
            await _link_issue(db, finding, matches[0])
            continue
        if matches:
            continue
        token = None
        if observed.auth_mode == "app":
            if observed.installation_id is None:
                raise DesignReviewError("design_followup_token_unavailable")
            # This existing token profile grants repository issue writes only.
            token = await github_app_auth_service.mint_repository_token(
                observed.installation_id, observed.owner, observed.repo,
                purpose="issue_difficulty", cache_subject="campaign_design_followup",
            )
        await _lock_scope(db, scope_id, observed)
        publication_destination = {"milestone": milestone} if milestone is not None else {"label": labels[0]}
        claimed = await db.scalar(update(CampaignDesignFinding).where(
            CampaignDesignFinding.id == finding.id, CampaignDesignFinding.publication == "pending",
            CampaignDesignFinding.accepted_at.is_(None),
        ).values(publication="uncertain", publication_destination=publication_destination).returning(CampaignDesignFinding.id)
          .execution_options(synchronize_session=False))
        await db.commit()
        if claimed is None:
            continue
        title = f"Design {finding.kind} — {finding.element}".splitlines()[0][:240]
        body = (f"{finding.marker}\n\nDesign review follow-up for #{source}.\n\n"
                f"## {finding.element}\n\nSeverity is {finding.severity}.\n\n{finding.detail}")
        try:
            issue = await client.create_issue(
                observed.owner, observed.repo, title=title, body=body, labels=labels, milestone=milestone, token=token,
            )
        except _REMOTE_ERRORS as error:
            logger.warning("design_followup_create_uncertain finding_id=%s error_type=%s",
                           finding.id, type(error).__name__)
            continue
        if _issue_matches(issue, observed.owner, observed.repo, finding.marker):
            await _link_issue(db, finding, issue)


async def _link_issue(db: AsyncSession, finding: CampaignDesignFinding, issue: dict) -> None:
    await db.execute(update(CampaignDesignFinding).where(
        CampaignDesignFinding.id == finding.id, CampaignDesignFinding.publication != "linked",
    ).values(publication="linked", followup_issue_number=issue["number"], followup_issue_url=issue["html_url"])
      .execution_options(synchronize_session=False))
    await db.commit()
