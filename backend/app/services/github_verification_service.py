"""GitHub PR verification and merge loop for autonomous dispatch."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import subprocess
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta, timezone
from hashlib import sha256

import httpx
from sqlalchemy import JSON, Select, and_, exists, func, inspect, or_, select, update
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.database import (
    AgentTeamPreset,
    AgentTeamSlot,
    GithubApprovalRequest,
    GithubAttemptScopeRevision,
    GithubHeadReview,
    GithubOwnerObservationPause,
    GithubRequiredCheckWatch,
    GithubRevisionReview,
    GithubWorkItem,
    GithubWorkspace,
    MailMessage,
    MailTeamMember,
    TeamGithubScope,
)
from app.models.schemas import InitialPathComparison, MailMessageCreate
from app.services.github_app_auth_service import GithubAppAuthError, github_app_auth_service
from app.services.agent_mail_service import agent_mail_service
from app.services.accepted_source_imports import matching_imported_paths, source_import_claim_conditions
from app.services.github_approval_service import (
    GithubApprovalError,
    IMPLEMENTATION_COMPLETION_ACTIONS,
    continuation_reasons,
    github_approval_service,
    reviewer_role_matches,
)
from app.services.github_client import (
    GithubClient,
    GithubClientResponseError,
    GithubMergeUnconfirmed,
    GithubTreeEntry,
    github_client,
)
from app.services.github_check_history_service import observe_tracked_checks
from app.services.github_check_observation import GithubCheckObservationError
from app.services import github_merge_attempt_service as merge_attempts
from app.services import required_ci_attention
from app.services.github_ci_watch_service import github_ci_watch_service
from app.services.github_terminal_revision_service import (
    TerminalRevisionContextChanged, complete_current_revision, lock_terminal_transition,
)
from app.services.github_dispatch_service import (
    dispatch_ref_contains_private_binding, github_dispatch_service, restored_escalation_reason,
)
from app.services.github_rate_limit_service import GithubRateLimited
from app.services.github_recovery_gate import (
    GithubRecoveryOnlyAttempt,
    configured_recovery_only_attempt,
)
from app.services.github_workspace_service import github_workspace_service
from app.services.initial_path_wait import InitialPathReason, initial_path_reason
from app.services.team_communication_policy import HUMAN_REVIEW_SUMMARY_GUIDANCE
from app.services.session_recovery import recover_session

from app.services.factory_delivery_policy import (
    check_runs_for_policy, claim_policy_context, effective_policy, policy_context, policy_context_conditions,
    required_check_blockers, scope_policy,
)
from app.utils.json_columns import same_json, same_value

_SUCCESS_CONCLUSIONS = {"success", "neutral", "skipped"}
_INCONCLUSIVE_CONCLUSIONS = {"cancelled", "timed_out"}
_STATUS_SUCCESS_STATES = {"success"}
_STATUS_FAILURE_STATES = {"failure", "error"}
_HUMAN_MERGE_NOTE_PREFIXES = (
    "Auto-merge blocked",
    "Auto-merge budget exhausted",
    "Auto-merge failed",
    "Auto-merge retry budget exhausted",
)
# The two human-merge fallbacks whose cause can clear without a person (#1037).
_CAP_FALLBACK_PREFIX = "Auto-merge budget exhausted"
_STALL_FALLBACK_PREFIX = "Auto-merge blocked: GitHub checks stalled"
_MERGE_TRANSIENT_STATUS_CODES = {405, 409, 422}
_CI_OBSERVATION_DEFERRED = "Required CI observation was deferred. The controller will check again."
# Escalations a late PR legitimately resolves: the agent said it was stuck, or Albiex Synth City
# inferred it from a timer. Anything not listed stays rejected by default.
_PR_OPENED_RECOVERABLE_ESCALATIONS = frozenset(
    {
        "plan_blocked",
        "owner_idle_timeout",
        "owner_offline",
        "leader_offline",
        "leader_ack_timeout",
        "brief_unread",
    }
)

logger = logging.getLogger(__name__)


class _InitialPlanUnverifiable(GithubApprovalError):
    def __init__(self, reason: InitialPathReason):
        super().__init__("initial_plan_unverifiable")
        self.note = reason.note


class ContinuationCompletionError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _draft_note(pr_number) -> str:
    return f"PR #{pr_number} is draft. The owner must mark it ready."


# What a merged-PR settlement must find unchanged under the terminal writer: the attempt, the scope's target and
# access, and (compared whole) the exact submitted revision.
_SETTLEMENT_ITEM_IDENTITY = (
    "id", "scope_id", "dispatch_status", "dispatch_nonce", "launch_id", "owner_slot_id", "active_scope_revision",
    "attempt_phase", "pr_number", "dispatch_head_ref", "dispatch_base_ref", "handoff_state",
)
_SETTLEMENT_SCOPE_IDENTITY = ("id", "preset_id", "repo_owner", "repo_name", "github_auth_mode", "enabled")
# What the superseded-revision merge (#972) must find unchanged at its last local read before the merge call.
_MERGE_FENCE_ITEM = (
    "id", "scope_id", "dispatch_status", "dispatch_nonce", "launch_id", "owner_slot_id", "active_scope_revision",
    "attempt_phase", "pr_number", "dispatch_head_ref", "dispatch_base_ref", "last_verified_sha",
    "approval_round_count", "ack_approval_round", "ack_enforcement_epoch", "ack_approver_member_id",
)
_MERGE_FENCE_NOTE_IDENTITY = (
    "id", "scope_id", "dispatch_status", "dispatch_nonce", "owner_slot_id", "active_scope_revision", "pr_number",
)
_MERGE_FENCE_SCOPE = ("id", "preset_id", "repo_owner", "repo_name", "github_auth_mode", "delivery_policy_revision")


def _latest_member(slot_id):
    """The id of the member currently occupying a slot: the latest by update time, then id (as the slot lookups do)."""
    other = aliased(MailTeamMember)
    return (select(other.id).where(other.team_slot_id == slot_id)
            .order_by(other.updated_at.desc(), other.id.desc()).limit(1).scalar_subquery())


def _same_value(column, value):
    """A null-safe equality; a JSON column holds a missing value as SQL NULL or as a JSON null."""
    if value is None:
        return same_json(column, None) if isinstance(column.type, JSON) else column.is_(None)
    return same_value(column, value)


class GithubVerificationService:
    def __init__(self) -> None:
        self._pr_ready_locks: dict[int, asyncio.Lock] = {}
        self._escalated_merge_cursors: dict[int, int] = {}
        # Inconsistent continuation states already logged in this process, so a stuck item logs once per state.
        self._logged_inconsistent: set[tuple] = set()
        # The items verification skipped in the current poll: read by the scheduler for #941's skipped-item detector.
        self.skipped_item_ids: set[int] = set()

    @staticmethod
    def _same_tree_entry(
        left: Mapping[str, GithubTreeEntry], right: Mapping[str, GithubTreeEntry], path: str,
    ) -> bool:
        a, b = left.get(path), right.get(path)
        if a is None or b is None:
            return a is None and b is None
        return (a.mode, a.object_type, a.sha) == (b.mode, b.object_type, b.sha)

    async def _base_side_paths(
        self,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        revision: GithubAttemptScopeRevision,
        client: GithubClient,
        token: str,
        pull: dict,
        head_sha: str,
        baseline_tree: Mapping[str, GithubTreeEntry],
        current_tree: Mapping[str, GithubTreeEntry],
        paths: set[str],
    ) -> set[str]:
        """The given paths that only a base update changed, so they are not scope growth (#1030).

        A path is base-side when the PR's own diff leaves it untouched both at the revision's baseline and at the
        head: each matches its merge base with the PR's current base tip. An edit of that path in the PR, before or
        after the baseline, is still the PR's own change. Any missing, foreign or unreadable evidence is inconclusive.
        """
        base = pull.get("base")
        base_ref = base.get("ref") if isinstance(base, dict) else None
        base_sha = base.get("sha") if isinstance(base, dict) else None
        try:
            expected_ref = await self.normalize_base_ref(scope, client, token=token, base_ref=item.dispatch_base_ref)
            if base_ref != expected_ref:
                raise ValueError("the PR base is not the item's dispatch base")
            merge_trees = []
            for commit_sha in (revision.baseline_head_sha, head_sha):
                merge_base = await client.get_merge_base(
                    scope.repo_owner, scope.repo_name, base_sha, commit_sha, token=token)
                snapshot = await client.get_commit_snapshot(
                    scope.repo_owner, scope.repo_name, merge_base, token=token)
                merge_trees.append(await client.get_recursive_tree(
                    scope.repo_owner, scope.repo_name, snapshot.tree_sha, token=token))
        except (ValueError, GithubClientResponseError, httpx.HTTPError) as exc:
            raise ContinuationCompletionError("continuation_diff_inconclusive") from exc
        at_baseline, at_head = merge_trees
        return {
            path for path in paths
            if self._same_tree_entry(baseline_tree, at_baseline, path)
            and self._same_tree_entry(current_tree, at_head, path)
        }

    @staticmethod
    def _changed_tree_paths(
        baseline: Mapping[str, GithubTreeEntry],
        current: Mapping[str, GithubTreeEntry],
    ) -> set[str]:
        def snapshot(
            entries: Mapping[str, GithubTreeEntry],
        ) -> dict[str, tuple[str, str, str]]:
            return {
                entry.path: (entry.mode, entry.object_type, entry.sha)
                for entry in entries.values()
                if entry.object_type != "tree"
            }

        baseline_paths = snapshot(baseline)
        current_paths = snapshot(current)
        return {
            path
            for path in baseline_paths.keys() | current_paths.keys()
            if baseline_paths.get(path) != current_paths.get(path)
        }

    @staticmethod
    async def _initial_plan_path_groups(db: AsyncSession, item: GithubWorkItem) -> tuple[list[str], list[str]] | None:
        """Read the current acknowledged first plan. Older attempts may have no normalized plan or file list."""
        row = (await db.execute(select(GithubApprovalRequest, _latest_member(item.owner_slot_id)).where(
            GithubApprovalRequest.work_item_id == item.id,
            GithubApprovalRequest.dispatch_nonce == item.dispatch_nonce,
            GithubApprovalRequest.request_kind == "initial_plan",
        ).order_by(GithubApprovalRequest.approval_round.desc(), GithubApprovalRequest.id.desc()).limit(1)
            .execution_options(populate_existing=True))).first()
        if row is None:
            return None
        request, owner_member_id = row
        if (request.status != "approved" or request.approval_round != item.ack_approval_round
                or request.owner_member_id != owner_member_id
                or request.leader_member_id != item.ack_approver_member_id or item.ack_received_at is None):
            raise _InitialPlanUnverifiable(InitialPathReason.INITIAL_PATHS_APPROVAL_MISMATCH)
        if request.request_message_id is None:
            raise _InitialPlanUnverifiable(InitialPathReason.INITIAL_PATHS_MAIL_UNLINKED)
        root = await db.get(MailMessage, request.request_message_id, populate_existing=True)
        if root is None:
            raise _InitialPlanUnverifiable(InitialPathReason.INITIAL_PATHS_MAIL_MISSING)
        mismatch = github_approval_service.linked_request_message_mismatch(
            request, root, delivery_key=f"github-approval:{request.id}:request",
        )
        if mismatch is not None:
            raise _InitialPlanUnverifiable(mismatch)
        try:
            groups = github_approval_service.linked_initial_plan_path_groups(root)
            if groups is None:
                return None
            paths, companions = groups
            normalize = github_approval_service._canonical_paths
            return normalize(paths), normalize(companions) if companions else []
        except GithubApprovalError as exc:
            raise _InitialPlanUnverifiable(InitialPathReason.INITIAL_PATHS_MAIL_PATHS_INVALID) from exc

    async def _initial_merge_paths(self, db: AsyncSession, item: GithubWorkItem) -> list[str] | None:
        groups = await self._initial_plan_path_groups(db, item)
        return sorted(set(groups[0]) | set(groups[1])) if groups is not None else None

    async def _compare_initial_paths(
        self, scope: TeamGithubScope, client: GithubClient, base_sha: str | None,
        head_sha: str, allowed_paths: list[str], companions: list[str],
    ) -> InitialPathComparison | InitialPathReason:
        if not base_sha:
            return InitialPathReason.INITIAL_PATHS_BASE_UNREADABLE
        try:
            token = await github_approval_service.github_read_token(scope)
            owner, repo = scope.repo_owner, scope.repo_name
            common_sha = await client.get_merge_base(owner, repo, base_sha, head_sha, token=token)
            common = await client.get_commit_snapshot(owner, repo, common_sha, token=token)
            head = await client.get_commit_snapshot(owner, repo, head_sha, token=token)
            common_tree = await client.get_recursive_tree(owner, repo, common.tree_sha, token=token)
            head_tree = await client.get_recursive_tree(owner, repo, head.tree_sha, token=token)
        except GithubRateLimited:
            raise
        except (GithubApprovalError, GithubAppAuthError, GithubClientResponseError, httpx.HTTPError):
            return InitialPathReason.INITIAL_PATHS_TREE_UNVERIFIABLE
        # The head's merge base excludes changes only inherited from the PR's base branch.
        in_scope, companion_files, outside = [], [], []
        for path in sorted(self._changed_tree_paths(common_tree, head_tree)):
            if github_approval_service.path_is_allowed(path, allowed_paths):
                in_scope.append(path)
            elif github_approval_service.path_is_allowed(path, companions):
                companion_files.append(path)
            else:
                outside.append(path)
        note = "initial_paths_out_of_scope: " + ", ".join(repr(path) for path in outside) if outside else None
        return InitialPathComparison(
            head_sha=head_sha, base_sha=base_sha, in_scope=in_scope,
            approved_companions=companion_files, outside_scope=outside, note=note,
        )

    async def _initial_path_hold(
        self, scope: TeamGithubScope, client: GithubClient, base_sha: str | None,
        head_sha: str, allowed_paths: list[str],
    ) -> str | None:
        outcome = await self._compare_initial_paths(scope, client, base_sha, head_sha, allowed_paths, [])
        return outcome.note

    async def _refresh_initial_path_readiness(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem, pull: dict, client: GithubClient,
    ) -> bool:
        head = self._head_sha(pull)
        if item.issue_type != "code" or item.active_scope_revision or not head:
            return True
        base = (pull.get("base") or {}).get("sha")
        prior = item.initial_paths_readiness or {}
        same_refs = prior.get("head") == head and prior.get("base") == base
        if same_refs and prior.get("comparison") is not None:
            return True
        context = {key: getattr(item, key) for key in (
            *_MERGE_FENCE_ITEM, "ack_received_at", "handoff_state", "verification_head_sha",
        )}
        comparison = None
        try:
            groups = await self._initial_plan_path_groups(db, item)
        except _InitialPlanUnverifiable as exc:
            note = exc.note
        else:
            if groups is None:
                return True
            try:
                outcome = await self._compare_initial_paths(scope, client, base, head, *groups)
                if isinstance(outcome, InitialPathReason):
                    note = outcome.note
                else:
                    read_auth = ({"token": await github_approval_service.github_read_token(scope)}
                                 if scope.github_auth_mode == "app" else {})
                    fresh = await client.get_pull(scope.repo_owner, scope.repo_name, item.pr_number, **read_auth)
                    if not isinstance(fresh.get("head"), dict) or not isinstance(fresh.get("base"), dict):
                        raise ValueError("PR head and base evidence are missing")
                    self._verify_pull_identity(fresh, scope, item, expected_base=pull["base"]["ref"])
                    if (self._classify_pull(fresh) != "open" or fresh.get("number") != item.pr_number
                            or self._head_sha(fresh) != head or fresh["base"].get("sha") != base):
                        note = InitialPathReason.INITIAL_PATHS_PR_CHANGED.note
                    else:
                        note = outcome.note
                        comparison = outcome.model_dump()
            except (ValueError, GithubApprovalError, GithubAppAuthError, GithubClientResponseError, httpx.HTTPError):
                note = InitialPathReason.INITIAL_PATHS_PR_UNREADABLE.note
        claim = await db.execute(update(GithubWorkItem).where(*(
            _same_value(getattr(GithubWorkItem, key), value) for key, value in context.items()
        )).values(initial_paths_readiness={"head": head, "base": base, "note": note, "comparison": comparison})
            .execution_options(synchronize_session=False))
        if claim.rowcount != 1:
            await db.rollback()
            await db.refresh(item)
            return False
        await db.commit()
        if comparison is None and (not same_refs or prior.get("note") != note):
            logger.warning(
                "First-plan path check for work item %s (head %s, base %s) at %s recorded %s",
                item.id, head, base, datetime.now(timezone.utc).isoformat(), note,
            )
        await db.refresh(item, attribute_names=["initial_paths_readiness"])
        return True

    async def submit_continuation_completion(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        scope: TeamGithubScope,
        *,
        authenticated_owner_member_id: int,
        authenticated_owner_slot_id: int,
        revision_number: int,
        dispatch_nonce: str,
        current_head_sha: str,
        result_summary: str,
        evidence: dict,
        lease_token: str,
        client: GithubClient | None = None,
    ) -> bool:
        client = client or github_client
        await db.refresh(item)
        if item.scope_id != scope.id:
            raise ContinuationCompletionError("scope_mismatch")
        if item.dispatch_nonce != dispatch_nonce:
            raise ContinuationCompletionError("stale_nonce")
        if item.owner_slot_id != authenticated_owner_slot_id:
            raise ContinuationCompletionError("not_item_owner")
        owner, _leader = await agent_mail_service._dispatch_participants(db, item)
        if owner is None or owner.id != authenticated_owner_member_id:
            raise ContinuationCompletionError("not_item_owner")
        revision = (
            await db.execute(
                select(GithubAttemptScopeRevision).where(
                    GithubAttemptScopeRevision.work_item_id == item.id,
                    GithubAttemptScopeRevision.dispatch_nonce == dispatch_nonce,
                    GithubAttemptScopeRevision.revision == revision_number,
                )
            )
        ).scalar_one_or_none()
        if revision is None:
            raise ContinuationCompletionError("scope_revision_not_found")
        await db.refresh(revision)
        if (
            item.active_scope_revision != revision.revision
            or revision.owner_slot_id != authenticated_owner_slot_id
            or revision.owner_member_id != authenticated_owner_member_id
            or revision.phase != "implementation"
        ):
            raise ContinuationCompletionError("stale_scope_revision")
        if revision.status not in {"active", "submitted"}:
            raise ContinuationCompletionError("scope_revision_not_active")
        if not IMPLEMENTATION_COMPLETION_ACTIONS.issubset(
            set(revision.allowed_actions)
        ):
            raise ContinuationCompletionError("continuation_actions_missing")
        workspace = await github_workspace_service.get_leased_workspace(db, item.id)
        if (
            workspace is None
            or workspace.id != revision.expected_workspace_id
            or workspace.lease_token is None
        ):
            raise ContinuationCompletionError("workspace_lease_changed")
        if not hmac.compare_digest(workspace.lease_token, lease_token):
            raise ContinuationCompletionError("lease_token_mismatch")
        if not github_approval_service.lease_token_matches(
            lease_token,
            revision.expected_lease_token_hash,
        ):
            raise ContinuationCompletionError("workspace_lease_changed")
        pr_number = item.pr_number
        if pr_number is None:
            raise ContinuationCompletionError("continuation_pr_required")
        token = await github_approval_service.github_read_token(scope)
        pull = await client.get_pull(
            scope.repo_owner,
            scope.repo_name,
            pr_number,
            token=token,
        )
        head = pull.get("head")
        github_head_sha = head.get("sha") if isinstance(head, dict) else None
        if pull.get("state") != "open":
            raise ContinuationCompletionError("continuation_pr_not_open")
        if github_head_sha != current_head_sha:
            raise ContinuationCompletionError("continuation_head_changed")
        current_snapshot = await client.get_commit_snapshot(
            scope.repo_owner,
            scope.repo_name,
            current_head_sha,
            token=token,
        )
        try:
            baseline_tree = await client.get_recursive_tree(
                scope.repo_owner,
                scope.repo_name,
                revision.baseline_tree_sha,
                token=token,
            )
            current_tree = await client.get_recursive_tree(
                scope.repo_owner,
                scope.repo_name,
                current_snapshot.tree_sha,
                token=token,
            )
        except GithubClientResponseError as exc:
            raise ContinuationCompletionError(
                "continuation_diff_inconclusive"
            ) from exc
        changed_paths = self._changed_tree_paths(baseline_tree, current_tree)
        outside_paths = {
            path for path in changed_paths
            if not github_approval_service.path_is_allowed(path, revision.allowed_paths)
        }
        if outside_paths:
            outside_paths -= await self._base_side_paths(
                scope, item, revision, client, token, pull, current_head_sha,
                baseline_tree, current_tree, outside_paths,
            )
        import_conditions = []
        if outside_paths:
            import_conditions = source_import_claim_conditions(item, revision, workspace, scope)
            try:
                async with asyncio.timeout(45):
                    imported = await matching_imported_paths(
                        db, item, revision, workspace, scope, current_tree,
                        outside_paths, current_head_sha, client=client, token=token,
                    )
            except (ValueError, TimeoutError, GithubClientResponseError, httpx.HTTPError) as exc:
                raise ContinuationCompletionError("continuation_import_inconclusive") from exc
            outside_paths -= imported
        if outside_paths:
            raise ContinuationCompletionError("continuation_paths_out_of_scope")
        if (
            revision.status == "submitted"
            and item.dispatch_status == "verifying"
            and revision.submitted_head_sha == current_head_sha
            and revision.result_summary == result_summary
            and revision.evidence == evidence
        ):
            return False
        if revision.status != "active" or item.dispatch_status != "dispatched":
            raise ContinuationCompletionError("stale_continuation_context")

        now = datetime.utcnow()
        item_result = await db.execute(
            update(GithubWorkItem)
            .where(
                GithubWorkItem.id == item.id,
                GithubWorkItem.dispatch_status == "dispatched",
                GithubWorkItem.dispatch_nonce == dispatch_nonce,
                GithubWorkItem.owner_slot_id == authenticated_owner_slot_id,
                GithubWorkItem.active_scope_revision == revision.revision,
                GithubWorkItem.pr_number == pr_number,
                *import_conditions,
                exists(
                    select(GithubWorkspace.id).where(
                        GithubWorkspace.id == workspace.id,
                        GithubWorkspace.leased_item_id == item.id,
                        GithubWorkspace.lease_token == lease_token,
                    )
                ),
            )
            .values(dispatch_status="verifying", verification_head_sha=current_head_sha,
                    verification_started_at=now, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        revision_result = await db.execute(
            update(GithubAttemptScopeRevision)
            .where(
                GithubAttemptScopeRevision.id == revision.id,
                GithubAttemptScopeRevision.status == "active",
                GithubAttemptScopeRevision.dispatch_nonce == dispatch_nonce,
                GithubAttemptScopeRevision.owner_slot_id
                == authenticated_owner_slot_id,
                GithubAttemptScopeRevision.owner_member_id
                == authenticated_owner_member_id,
                GithubAttemptScopeRevision.expected_workspace_id == workspace.id,
            )
            .values(
                status="submitted",
                result_summary=result_summary,
                evidence=evidence,
                submitted_head_sha=current_head_sha,
                submitted_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if item_result.rowcount != 1 or revision_result.rowcount != 1:
            await db.rollback()
            raise ContinuationCompletionError("stale_continuation_context")
        await db.commit()
        await db.refresh(item)
        return True

    async def submit_diagnostic_completion(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        scope: TeamGithubScope,
        *,
        authenticated_owner_member_id: int,
        authenticated_owner_slot_id: int,
        revision_number: int,
        dispatch_nonce: str,
        current_head_sha: str,
        result_summary: str,
        evidence: dict,
        lease_token: str,
        client: GithubClient | None = None,
    ) -> bool:
        client = client or github_client
        await db.refresh(item)
        if item.scope_id != scope.id:
            raise ContinuationCompletionError("scope_mismatch")
        if item.dispatch_nonce != dispatch_nonce:
            raise ContinuationCompletionError("stale_nonce")
        if item.owner_slot_id != authenticated_owner_slot_id:
            raise ContinuationCompletionError("not_item_owner")
        owner, _leader = await agent_mail_service._dispatch_participants(db, item)
        if owner is None or owner.id != authenticated_owner_member_id:
            raise ContinuationCompletionError("not_item_owner")
        revision = (
            await db.execute(
                select(GithubAttemptScopeRevision).where(
                    GithubAttemptScopeRevision.work_item_id == item.id,
                    GithubAttemptScopeRevision.dispatch_nonce == dispatch_nonce,
                    GithubAttemptScopeRevision.revision == revision_number,
                )
            )
        ).scalar_one_or_none()
        if revision is None:
            raise ContinuationCompletionError("scope_revision_not_found")
        await db.refresh(revision)
        if (
            revision.owner_slot_id != authenticated_owner_slot_id
            or revision.owner_member_id != authenticated_owner_member_id
            or revision.phase != "diagnostic"
        ):
            raise ContinuationCompletionError("stale_scope_revision")
        workspace = await github_workspace_service.get_leased_workspace(db, item.id)
        if (
            workspace is None
            or workspace.id != revision.expected_workspace_id
            or workspace.lease_token is None
        ):
            raise ContinuationCompletionError("workspace_lease_changed")
        if not hmac.compare_digest(workspace.lease_token, lease_token):
            raise ContinuationCompletionError("lease_token_mismatch")
        if not github_approval_service.lease_token_matches(
            lease_token,
            revision.expected_lease_token_hash,
        ):
            raise ContinuationCompletionError("workspace_lease_changed")
        if item.pr_number is None:
            raise ContinuationCompletionError("continuation_pr_required")
        token = await github_approval_service.github_read_token(scope)
        pull = await client.get_pull(
            scope.repo_owner,
            scope.repo_name,
            item.pr_number,
            token=token,
        )
        head = pull.get("head")
        github_head_sha = head.get("sha") if isinstance(head, dict) else None
        if pull.get("state") != "open":
            raise ContinuationCompletionError("continuation_pr_not_open")
        if github_head_sha != current_head_sha:
            raise ContinuationCompletionError("continuation_head_changed")
        snapshot = await client.get_commit_snapshot(
            scope.repo_owner,
            scope.repo_name,
            current_head_sha,
            token=token,
        )
        if snapshot.tree_sha != revision.baseline_tree_sha:
            raise ContinuationCompletionError("diagnostic_tree_not_restored")
        confirmed_pull = await client.get_pull(
            scope.repo_owner,
            scope.repo_name,
            item.pr_number,
            token=token,
        )
        confirmed_head = confirmed_pull.get("head")
        confirmed_head_sha = (
            confirmed_head.get("sha") if isinstance(confirmed_head, dict) else None
        )
        if (
            confirmed_pull.get("state") != "open"
            or confirmed_head_sha != current_head_sha
        ):
            raise ContinuationCompletionError("continuation_head_changed")

        envelope = dict(revision.evidence) if isinstance(revision.evidence, dict) else {}
        envelope["version"] = 1
        envelope["diagnostic_completion"] = dict(evidence)
        if (
            revision.status == "completed"
            and item.dispatch_status == "escalated"
            and item.attempt_phase == "implementation"
            and item.active_scope_revision == 0
            and revision.result_summary == result_summary
            and revision.evidence == envelope
        ):
            return False
        completion_from_active = (
            revision.status == "active"
            and item.dispatch_status == "dispatched"
        )
        completion_from_exhaustion = (
            revision.status == "exhausted"
            and item.dispatch_status == "escalated"
            and item.escalation_reason == "continuation_budget_exhausted"
        )
        if not (
            (completion_from_active or completion_from_exhaustion)
            and item.attempt_phase == "diagnostic"
            and item.active_scope_revision == revision.revision
        ):
            raise ContinuationCompletionError("stale_continuation_context")

        now = datetime.utcnow()
        expected_item_status = (
            "escalated" if completion_from_exhaustion else "dispatched"
        )
        expected_revision_status = (
            "exhausted" if completion_from_exhaustion else "active"
        )
        item_conditions = [
            GithubWorkItem.id == item.id,
            GithubWorkItem.dispatch_status == expected_item_status,
            GithubWorkItem.dispatch_nonce == dispatch_nonce,
            GithubWorkItem.owner_slot_id == authenticated_owner_slot_id,
            GithubWorkItem.active_scope_revision == revision.revision,
            GithubWorkItem.attempt_phase == "diagnostic",
            GithubWorkItem.pr_number.is_not(None),
            exists(
                select(GithubWorkspace.id).where(
                    GithubWorkspace.id == workspace.id,
                    GithubWorkspace.leased_item_id == item.id,
                    GithubWorkspace.lease_token == lease_token,
                )
            ),
        ]
        if completion_from_exhaustion:
            item_conditions.append(
                GithubWorkItem.escalation_reason
                == "continuation_budget_exhausted"
            )
        item_result = await db.execute(
            update(GithubWorkItem)
            .where(*item_conditions)
            .values(
                dispatch_status="escalated",
                recovery_escalated_at=now,
                escalation_reason=restored_escalation_reason(revision),
                status_note=(
                    "Diagnostic restoration verified. Propose the smallest bounded "
                    "implementation continuation supported by the evidence."
                ),
                active_scope_revision=0,
                attempt_phase="implementation",
                continuation_nudged_at=None,
                continuation_activated_at=None,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        revision_result = await db.execute(
            update(GithubAttemptScopeRevision)
            .where(
                GithubAttemptScopeRevision.id == revision.id,
                GithubAttemptScopeRevision.status == expected_revision_status,
                GithubAttemptScopeRevision.phase == "diagnostic",
                GithubAttemptScopeRevision.dispatch_nonce == dispatch_nonce,
                GithubAttemptScopeRevision.owner_slot_id
                == authenticated_owner_slot_id,
                GithubAttemptScopeRevision.owner_member_id
                == authenticated_owner_member_id,
                GithubAttemptScopeRevision.expected_workspace_id == workspace.id,
            )
            .values(
                status="completed",
                result_summary=result_summary,
                evidence=envelope,
                completed_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if item_result.rowcount != 1 or revision_result.rowcount != 1:
            await db.rollback()
            raise ContinuationCompletionError("stale_continuation_context")
        await self._record_revision_outcome(
            db, item, revision, "completed",
            source="github_verification_service.submit_diagnostic_completion")
        await db.commit()
        await db.refresh(item)
        await github_dispatch_service.notify_owner(
            db,
            item,
            subject="Diagnostic restoration verified",
            body_markdown=(
                f"Diagnostic revision {revision.revision} restored the baseline tree. "
                "Propose the smallest bounded implementation continuation supported "
                "by the recorded evidence."
            ),
            payload={
                "kind": "github_dispatch_diagnostic_completed",
                "work_item_id": item.id,
                "pr_number": item.pr_number,
                "scope_revision": revision.revision,
            },
            delivery_key=f"github-diagnostic:{revision.id}:completed",
        )
        return True

    async def normalize_base_ref(
        self,
        scope: TeamGithubScope,
        client: GithubClient,
        *,
        token: str | None,
        base_ref: str | None = None,
    ) -> str:
        base_ref = scope.base_ref if base_ref is None else base_ref
        if base_ref == "origin/HEAD":
            repository = await client.get_repository(
                scope.repo_owner, scope.repo_name, token=token
            )
            candidate = repository.get("default_branch")
            if not isinstance(candidate, str) or not candidate:
                raise ValueError("GitHub repository has no default branch")
        elif base_ref.startswith("origin/"):
            candidate = base_ref.removeprefix("origin/")
        else:
            candidate = base_ref
        if not candidate or candidate == "HEAD" or candidate.startswith("refs/"):
            raise ValueError(f"Unsupported GitHub base ref: {base_ref}")
        try:
            result = subprocess.run(
                ["git", "check-ref-format", "--branch", candidate],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("Unable to validate GitHub base branch") from exc
        if result.returncode != 0:
            raise ValueError(f"Invalid GitHub base branch: {candidate}")
        return candidate

    @staticmethod
    def pull_title(item: GithubWorkItem, owner_slot: AgentTeamSlot) -> str:
        return (
            f"[{owner_slot.display_name}] {item.issue_title} "
            f"(#{item.issue_number})"
        )

    @staticmethod
    def pull_body(item: GithubWorkItem, *, head_ref: str) -> str:
        body = (
            f"Closes #{item.issue_number}\n\n"
            f"{item.issue_title}\n\n"
            "---\n"
            "Albiex Synth City provenance\n"
            f"- Work item: {item.id}\n"
            f"- Owner slot: {item.owner_slot_id}"
        )
        if not dispatch_ref_contains_private_binding(head_ref, item.dispatch_nonce):
            body += f"\n- Head ref: {head_ref}"
        return body

    @staticmethod
    def pull_is_draft(item: GithubWorkItem) -> bool:
        return item.issue_type != "design"

    @staticmethod
    def _classify_pull(pull: dict) -> str | None:
        """Classify fields present in both list and single-pull responses."""
        if "merged_at" not in pull:
            return None
        state = pull.get("state")
        merged_at = pull["merged_at"]
        if state == "open" and merged_at is None:
            return "open"
        if state == "closed" and merged_at is not None:
            return "merged"
        if state == "closed" and merged_at is None:
            return "closed_unmerged"
        return None

    @staticmethod
    def _verify_pull_identity(
        pull: dict,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        *,
        expected_base: str,
        verify_author: bool = True,
    ) -> None:
        expected_repo = f"{scope.repo_owner}/{scope.repo_name}"
        base_repo = ((pull.get("base") or {}).get("repo") or {}).get("full_name")
        head = pull.get("head") or {}
        head_repo = (head.get("repo") or {}).get("full_name")
        if base_repo != expected_repo or head_repo != expected_repo:
            raise ValueError(
                f"PR repository does not match {expected_repo}"
            )
        if item.dispatch_head_ref is None or head.get("ref") != item.dispatch_head_ref:
            raise ValueError("PR head does not match the prepared dispatch head")
        if (pull.get("base") or {}).get("ref") != expected_base:
            raise ValueError("PR base does not match the prepared dispatch base")
        if verify_author and scope.github_auth_mode == "app":
            if not settings.github_app_bot_login:
                raise ValueError("app_mode_bot_login_unset")
            if (pull.get("user") or {}).get("login") != settings.github_app_bot_login:
                raise ValueError("PR author does not match the configured GitHub App bot")

    async def report_pr_opened(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        scope: TeamGithubScope,
        pr_number: int,
        client: GithubClient,
    ) -> None:
        recoverable = (
            item.dispatch_status == "escalated"
            and item.escalation_reason in _PR_OPENED_RECOVERABLE_ESCALATIONS
        )
        if item.dispatch_status != "dispatched" and not recoverable:
            raise ValueError(
                f"pr_opened is only valid for dispatched work items, or escalated "
                f"items with a recoverable reason; current status is "
                f"{item.dispatch_status} ({item.escalation_reason})"
            )
        if item.dispatch_base_ref is None:
            raise ValueError("prepared dispatch base is missing")
        expected_base = await self.normalize_base_ref(
            scope,
            client,
            token=None,
            base_ref=item.dispatch_base_ref,
        )
        pull = await client.get_pull(scope.repo_owner, scope.repo_name, pr_number)
        self._verify_pull_identity(
            pull,
            scope,
            item,
            expected_base=expected_base,
        )
        verdict = self._classify_pull(pull)
        if verdict is None:
            raise ValueError("GitHub returned a pull request state Albiex Synth City cannot classify")
        # A decision made while GitHub answered wins. An operator's stop or a retry request can leave an escalated
        # item in the same attempt, so both fields are compared too.
        await lock_terminal_transition(db, item, "escalation_reason", "retry_requested_at")
        if verdict == "closed_unmerged":
            await github_dispatch_service.escalate_without_notification(
                db,
                item,
                "pr_closed_unmerged",
                f"PR #{pr_number} was closed without being merged.",
            )
            return
        if recoverable:
            item.escalation_reason = None
            item.retry_requested_at = None
        await self._record_selected_pull(db, scope, item, pull, verdict, client=client)

    async def report_pr_ready(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        scope: TeamGithubScope,
        head_ref: str,
        lease_token: str,
        client: GithubClient,
    ) -> int:
        lock = self._pr_ready_locks.setdefault(item.id, asyncio.Lock())
        async with lock:
            item = (
                await db.execute(
                    select(GithubWorkItem)
                    .where(GithubWorkItem.id == item.id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()
            workspace = (
                await db.execute(
                    select(GithubWorkspace).where(
                        GithubWorkspace.scope_id == scope.id,
                        GithubWorkspace.leased_item_id == item.id,
                        GithubWorkspace.lease_token == lease_token,
                    )
                )
            ).scalar_one_or_none()
            if workspace is None:
                raise ValueError("workspace_lease_changed")
            if item.dispatch_head_ref is None:
                raise ValueError("prepared dispatch head is missing")
            if item.dispatch_base_ref is None:
                raise ValueError("prepared dispatch base is missing")
            if head_ref != item.dispatch_head_ref:
                raise ValueError("reported head does not match the prepared dispatch head")
            if item.pr_number is not None:
                return int(item.pr_number)
            if item.dispatch_status != "dispatched":
                raise ValueError(
                    f"pr_ready is only valid for dispatched work items; current status is "
                    f"{item.dispatch_status}"
                )
            if scope.github_auth_mode != "app":
                raise ValueError("pr_ready requires GitHub App authentication")
            if scope.github_app_installation_id is None:
                raise ValueError("app_installation_id_missing")
            if not settings.github_app_bot_login:
                raise ValueError("app_mode_bot_login_unset")

            github_app_auth_service.require_configuration(require_bot_login=True)
            token = await github_app_auth_service.mint_repository_token(
                scope.github_app_installation_id,
                scope.repo_owner,
                scope.repo_name,
                purpose="pull_request",
                cache_subject="backend",
            )

            remote_ref = await client.get_ref(
                scope.repo_owner,
                scope.repo_name,
                head_ref,
                token=token,
            )
            if remote_ref is None:
                raise ValueError("remote_head_not_found")
            if remote_ref.get("ref") != f"refs/heads/{head_ref}":
                raise ValueError("remote_head_mismatch")

            base = await self.normalize_base_ref(
                scope,
                client,
                token=token,
                base_ref=item.dispatch_base_ref,
            )
            pulls = await self._list_attempt_pulls(
                scope,
                client,
                head_ref=head_ref,
                base=base,
                token=token,
            )
            selected = await self._reconcile_attempt_pulls(
                db,
                scope,
                item,
                pulls,
                expected_base=base,
                verify_author=True,
                client=client,
            )
            if selected is not None:
                return selected

            owner_slot = await db.get(AgentTeamSlot, item.owner_slot_id)
            if owner_slot is None:
                raise ValueError("owner_slot_missing")
            try:
                created = await client.create_pull(
                    scope.repo_owner,
                    scope.repo_name,
                    title=self.pull_title(item, owner_slot),
                    head=head_ref,
                    base=base,
                    body=self.pull_body(item, head_ref=head_ref),
                    draft=self.pull_is_draft(item),
                    token=token,
                )
            except httpx.TimeoutException:
                created = None
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 422:
                    raise
                created = None

            if created is None:
                pulls = await self._list_attempt_pulls(
                    scope,
                    client,
                    head_ref=head_ref,
                    base=base,
                    token=token,
                )
                selected = await self._reconcile_attempt_pulls(
                    db,
                    scope,
                    item,
                    pulls,
                    expected_base=base,
                    verify_author=True,
                    client=client,
                )
                if selected is None:
                    raise ValueError("pull_creation_outcome_unresolved")
                return selected

            selected = await self._reconcile_attempt_pulls(
                db,
                scope,
                item,
                [created],
                expected_base=base,
                verify_author=False,
                client=client,
            )
            if selected is None:
                raise ValueError("pull_creation_returned_no_pull")
            return selected

    async def _list_attempt_pulls(
        self,
        scope: TeamGithubScope,
        client: GithubClient,
        *,
        head_ref: str,
        base: str,
        token: str,
    ) -> list[dict]:
        return await client.list_pulls_for_head(
            scope.repo_owner,
            scope.repo_name,
            head=f"{scope.repo_owner}:{head_ref}",
            base=base,
            state="all",
            token=token,
        )

    @staticmethod
    def _pull_number(pull: dict) -> int:
        number = pull.get("number")
        if not isinstance(number, int) or number <= 0:
            raise ValueError("GitHub returned a pull request without a valid number")
        return number

    async def _reconcile_attempt_pulls(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        pulls: list[dict],
        *,
        expected_base: str,
        verify_author: bool,
        client: GithubClient | None = None,
    ) -> int | None:
        unique_pulls: dict[int, dict] = {}
        for pull in pulls:
            number = self._pull_number(pull)
            previous = unique_pulls.get(number)
            if previous is not None and previous != pull:
                raise ValueError(
                    f"GitHub returned conflicting representations for PR #{number}"
                )
            unique_pulls[number] = pull

        classified: list[tuple[dict, str]] = []
        invalid: list[str] = []
        for pull in unique_pulls.values():
            verdict = self._classify_pull(pull)
            if verdict is None:
                invalid.append(str(pull["number"]))
            else:
                classified.append((pull, verdict))
        if invalid:
            raise ValueError(
                "GitHub returned unclassifiable pull request(s): " + ", ".join(invalid)
            )

        for verdict in ("open", "merged", "closed_unmerged"):
            selected = [pull for pull, state in classified if state == verdict]
            if not selected:
                continue
            for pull in selected:
                self._verify_pull_identity(
                    pull,
                    scope,
                    item,
                    expected_base=expected_base,
                    verify_author=verify_author,
                )
                self._pull_number(pull)

            await lock_terminal_transition(db, item)  # A decision made while GitHub answered wins.
            numbers = sorted(self._pull_number(pull) for pull in selected)
            if verdict == "open":
                if len(selected) > 1:
                    item.status_note = (
                        "Multiple open pull requests match this dispatch head: "
                        + ", ".join(f"#{number}" for number in numbers)
                    )
                    item.updated_at = datetime.utcnow()
                    await db.commit()
                    raise ValueError(item.status_note)
                await self._record_selected_pull(
                    db,
                    scope,
                    item,
                    selected[0],
                    "open",
                    client=client,
                )
                return numbers[0]
            if verdict == "merged":
                chosen = max(selected, key=self._pull_number)
                item.pr_number = self._pull_number(chosen)
                await self._mark_merged_with_fact(
                    db, item, chosen, source="github_verification_service._reconcile_attempt_pulls")
                item.status_note = (
                    "Merged pull requests found for this dispatch head: "
                    + ", ".join(f"#{number}" for number in numbers)
                )
                await db.commit()
                await self._notify_blocker_merged(db, scope, item)
                return int(item.pr_number)

            await github_dispatch_service.escalate_without_notification(
                db,
                item,
                "pr_closed_unmerged",
                "Pull requests closed without merge for this dispatch head: "
                + ", ".join(f"#{number}" for number in numbers),
            )
            raise ValueError(item.status_note or "pr_closed_unmerged")
        return None

    async def _record_selected_pull(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        pull: dict,
        verdict: str,
        *,
        client: GithubClient | None = None,
    ) -> None:
        from app.services.github_review_round_service import warn_before_first_round, wake_review_notices

        pr_number = self._pull_number(pull)
        head_sha = self._head_sha(pull)
        new_pull = item.pr_number != pr_number
        awaiting_amendment_completion = False
        if (verdict == "open" and item.issue_type != "design" and item.pr_number in (None, pr_number)
                and item.dispatch_status == "dispatched" and item.ack_received_at is not None):
            revision = await self._active_scope_revision(db, item)
            awaiting_amendment_completion = (revision is not None and revision.status == "active"
                and revision.phase == "implementation" and revision.origin_kind == "scope_amendment"
                and revision.owner_slot_id == item.owner_slot_id)
        if (
            item.pr_number != pr_number
            or item.verification_head_sha != head_sha
            or item.verification_started_at is None
        ):
            item.verification_head_sha = head_sha
            item.verification_started_at = datetime.utcnow()
        item.pr_number = pr_number
        item.last_verified_sha = None
        if verdict == "merged":
            await self._mark_merged_with_fact(
                db, item, pull, source="github_verification_service._record_selected_pull")
            await db.commit()
            await self._notify_blocker_merged(db, scope, item)
            return
        item.updated_at = datetime.utcnow()  # The Mail about a design PR commits. Nothing may be written after it.
        if item.issue_type == "design":
            item.dispatch_status = "awaiting_human_review"
            item.status_note = f"Design PR #{pr_number} is ready for human review."
            await github_dispatch_service.notify_team(
                db,
                item=item,
                subject="Design PR ready for review",
                body_markdown=(
                    f"Design PR #{pr_number} is ready for human review for "
                    f"issue #{item.issue_number}: {item.issue_title}\n\n"
                    + HUMAN_REVIEW_SUMMARY_GUIDANCE
                ),
                payload={
                    "kind": "github_dispatch_design_pr_ready",
                    "work_item_id": item.id,
                    "pr_number": pr_number,
                },
            )
        elif not awaiting_amendment_completion:
            item.dispatch_status = "verifying"
            item.status_note = None
        notices = await warn_before_first_round(db, item, scope) if new_pull and item.issue_type == "code" else []
        await db.commit()
        await wake_review_notices(db, notices)
        if client is not None:
            await self._refresh_initial_path_readiness(db, scope, item, pull, client)

    async def process_scope(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        client: GithubClient | None = None,
        recovery_only_attempt: GithubRecoveryOnlyAttempt | None = None,
    ) -> None:
        client = client or github_client
        scope_id = scope.id
        closure_cutoff = datetime.utcnow()
        self.skipped_item_ids = set()
        await self._repair_exhausted_diagnostic_notifications(
            db, scope, recovery_only_attempt=recovery_only_attempt
        )
        await github_approval_service.settle_ended_amendments(
            db, scope, *(recovery_only_attempt.item_filters() if recovery_only_attempt else ()))
        item_ids = (
            await db.execute(
                select(GithubWorkItem.id).where(
                    GithubWorkItem.scope_id == scope.id,
                    or_(GithubWorkItem.pr_number.is_not(None), and_(
                        GithubWorkItem.active_scope_revision > 0, GithubWorkItem.ack_received_at.is_(None))),
                    GithubWorkItem.dispatch_status.in_(
                        (
                            "dispatched",
                            "verifying",
                            "ready_for_review",
                            "awaiting_human_review",
                        )
                    ),
                    *(recovery_only_attempt.item_filters() if recovery_only_attempt else ()),
                )
            )
        ).scalars().all()

        for item_id in item_ids:
            # A rejected terminal claim rolls back and expires ORM objects.
            # Read each next item explicitly, with its current state.
            item = await db.get(GithubWorkItem, item_id, populate_existing=True)
            if item is None or item.dispatch_status not in (
                    "dispatched", "verifying", "ready_for_review", "awaiting_human_review"):
                continue
            revision = None
            snapshot, pr_number = self._state_snapshot(item), item.pr_number
            try:
                stopped = await self._stopping_amendment(db, item)
                if pr_number is None:
                    if stopped is not None and stopped["status"] not in ("proposed", "approved"):
                        await self._record_stopped_note(db, scope, item_id, stopped)
                    continue
                if stopped is not None:
                    # A stopped amendment cannot advance old source through CI.
                    # Only an external merge or eligible superseded path is observed.
                    await self._settle_merged_revision(
                        db, scope, item, client, statuses=("active", "submitted", "completed"),
                        item_statuses=("dispatched", "verifying", "ready_for_review", "awaiting_human_review"),
                        source="github_verification_service._settle_merged_while_round_stopped")
                    if inspect(item).unloaded:
                        await db.refresh(item)
                    await self._observe_superseded_revision(db, scope, item, client)
                    await self._record_stopped_note(db, scope, item_id, stopped)
                    continue
                if item.dispatch_status in ("dispatched", "verifying"):
                    revision = await self._active_scope_revision(db, item)
                    if item.active_scope_revision > 0:
                        if revision is None:
                            settled = await self._settled_revision(db, item)
                            if settled is not None:
                                await self._observe_settled_revision(db, scope, item, client, settled)
                            elif await self._superseded_revision(db, item) is not None:
                                await self._observe_superseded_revision(db, scope, item, client)
                            else:
                                # #1080: a completed revision that is not a positive settlement still settles a merged
                                # PR; the item counts as skipped only while it stays verifying.
                                snapshot = self._state_snapshot(item)
                                await self._settle_merged_revision(db, scope, item, client, statuses=("completed",))
                                if await db.scalar(select(GithubWorkItem.dispatch_status).where(
                                        GithubWorkItem.id == snapshot[0])) == "verifying":
                                    self._log_inconsistent_once(None, snapshot=snapshot)
                            continue
                        if revision.phase == "diagnostic":
                            if item.dispatch_status != "dispatched":
                                revision.status = "exhausted"
                                await github_dispatch_service.escalate(
                                    db,
                                    item,
                                    "continuation_invalid_state",
                                    "An active diagnostic continuation entered a review state.",
                                )
                                await db.commit()
                                continue
                            await self._observe_diagnostic_checks(
                                db,
                                scope,
                                item,
                                revision,
                                client,
                            )
                            continue
                        if item.dispatch_status == "dispatched":
                            # The revision's work is not submitted, but a merged PR is an external fact (#1078).
                            await self._settle_merged_revision(db, scope, item, client, statuses=("active",))
                            continue
                    await self._verify_item(
                        db,
                        scope,
                        item,
                        client,
                        revision=revision,
                    )
                elif await self._superseded_revision(db, item) is not None:
                    await self._observe_superseded_revision(db, scope, item, client)
                else:
                    await self._process_review_item(db, scope, item, client)
                # Repeated failed-head reads can return without another state write.
                # Persist the successful read even when that path uses no retry.
                if any(inspect(item).attrs[name].history.has_changes() for name in (
                    "checks_unavailable_since", "checks_unavailable_reason", "checks_unavailable_head_sha"
                )):
                    await db.commit()
            except TerminalRevisionContextChanged:
                await db.rollback()
                await db.refresh(scope)
                logger.info("Terminal attempt changed; no merge transition recorded")
            except (GithubRateLimited, GithubClientResponseError):
                await db.rollback()
                await db.refresh(scope)
                if pr_number is not None:
                    await self._replace_unread_draft_note(db, snapshot, int(pr_number))
                raise
            except GithubCheckObservationError as exc:
                # Missing or ambiguous CI evidence must not consume a retry or
                # diagnostic budget. Continue polling the other work items.
                head = getattr(exc, "head_sha", None)
                watched_head = item.verification_head_sha
                if not await self._claim_for_error_note(db, scope, item, revision):
                    continue
                await db.refresh(item, ["checks_unavailable_since", "checks_unavailable_reason",
                                        "checks_unavailable_head_sha", "verification_head_sha"])
                if item.verification_head_sha not in (watched_head, head):
                    await db.commit()
                    continue
                required_ci_attention.note_unreadable(
                    item, required_ci_attention.error_reason(exc), head_sha=head)
                self._set_failure_note(
                    item, f"GitHub checks are unavailable; will poll again: {exc}"
                )
                item.updated_at = datetime.utcnow()
                await db.commit()
            except httpx.HTTPError as exc:
                logger.exception(
                    "GitHub verification failed for work item %s", item.id
                )
                note = f"GitHub verification failed; will retry: {exc}"
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403):
                    note = f"GitHub authentication or permissions failed (HTTP {exc.response.status_code})."
                if not await self._claim_for_error_note(db, scope, item, revision, "verification_head_sha"):
                    continue
                self._set_failure_note(item, note)
                item.updated_at = datetime.utcnow()
                await db.commit()

        await self._reconcile_escalated_merges(
            db, scope, client, recovery_only_attempt=recovery_only_attempt
        )
        if recovery_only_attempt is None:
            from app.services.github_issue_closure_service import process_issue_closures

            try:
                await process_issue_closures(db, scope_id, client, due_before=closure_cutoff)
            except GithubRateLimited:
                raise
            except Exception as exc:
                await recover_session(db, exc, discard=True)
                logger.warning("issue_closure_failed error_type=%s", type(exc).__name__)
        # #940: the generated summary comment, only after every decision above has been committed. It reads no gate,
        # changes no status and never raises into the poll.
        try:
            from app.services.github_summary_publication_service import github_summary_publication_service

            if inspect(scope).expired:
                await db.refresh(scope)
            await github_summary_publication_service.publish_scope(db, scope, client)
        except Exception as exc:
            await recover_session(db, exc, discard=True)
            logger.warning("summary_publication_failed error_type=%s", type(exc).__name__)

    @staticmethod
    async def _stopping_amendment(db: AsyncSession, item: GithubWorkItem) -> RowMapping | None:
        """The last scope amendment of the attempt while it stops the item, or ``None`` (#3426).

        An amendment clears the acknowledgement until a revision is acknowledged or a proven earlier acknowledgement
        is restored. A later acknowledged active continuation replaces the amendment.
        """
        if item.ack_received_at is not None:
            return None
        row = GithubAttemptScopeRevision
        attempt = (row.work_item_id == item.id, row.dispatch_nonce == item.dispatch_nonce)
        amendment = (await db.execute(
            select(row.id, row.revision, row.status, row.dispatch_nonce, row.approval_request_id)
            .where(*attempt, row.origin_kind == "scope_amendment").order_by(row.revision.desc()).limit(1)
        )).mappings().first()
        if amendment is None or await db.scalar(select(exists(select(row.id).where(
                *attempt, row.revision == item.active_scope_revision, row.revision > amendment["revision"],
                row.approved_at.is_not(None), row.acknowledged_at.is_not(None))))):
            return None
        return amendment

    @staticmethod
    async def _record_stopped_note(
        db: AsyncSession, scope: TeamGithubScope, item_id: int, amendment: RowMapping,
    ) -> None:
        """Say on the item why it waits, once per state. A superseded revision keeps its own, more exact reason."""
        item = await db.get(GithubWorkItem, item_id, populate_existing=True)
        if item is None or item.dispatch_status not in (
                "dispatched", "verifying", "ready_for_review", "awaiting_human_review"):
            return
        status = amendment["status"]
        reason = {
            "proposed": "waits for the Leader's decision.",
            "approved": "waits for the owner's acknowledgement.",
        }.get(status)
        if reason is None:
            _conditions, misfit = await github_approval_service.earlier_ack_conditions(
                db, item, scope, restoring_request_id=amendment["approval_request_id"])
            reason = (f"was {status}. The earlier approval was not restored: "
                      f"{misfit or 'it could not be verified when the amendment ended'}. "
                      + ("" if status == "rejected" else "It is checked again at each poll. ") +
                      "A new approved revision and the owner's acknowledgement are required.")
        prefix = "Work is stopped" if item.pr_number is None else "Checks and merge are stopped"
        note = f"{prefix}: scope amendment revision {amendment['revision']} {reason}"
        row = GithubAttemptScopeRevision
        stopped = (
            GithubWorkItem.id == item_id, GithubWorkItem.dispatch_nonce == amendment["dispatch_nonce"],
            _same_value(GithubWorkItem.pr_number, item.pr_number),
            GithubWorkItem.ack_received_at.is_(None),
            GithubWorkItem.dispatch_status.in_(("dispatched", "verifying", "ready_for_review", "awaiting_human_review")),
            func.coalesce(GithubWorkItem.status_note, "") != note,
            exists(select(row.id).where(row.id == amendment["id"], row.status == status)),
            ~exists(select(row.id).where(
                row.work_item_id == GithubWorkItem.id, row.dispatch_nonce == GithubWorkItem.dispatch_nonce,
                row.revision == GithubWorkItem.active_scope_revision, row.status == "superseded")),
        )
        if await db.scalar(select(GithubWorkItem.id).where(*stopped)) is None:
            return
        await db.execute(update(GithubWorkItem).where(*stopped).values(
            status_note=note, updated_at=datetime.utcnow()).execution_options(synchronize_session=False))
        await db.commit()

    async def _reconcile_escalated_merges(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        client: GithubClient,
        *,
        recovery_only_attempt: GithubRecoveryOnlyAttempt | None,
    ) -> None:
        """Observe at most eight preserved PRs without granting recovery authority."""
        # Callers can retain a detached scope across polling sessions. Rollback
        # can also expire its attributes. Read identity without loading fields.
        identity = inspect(scope).identity
        if identity is None:
            return
        scope_id = identity[0]
        scope = await db.get(TeamGithubScope, scope_id, populate_existing=True)
        if scope is None:
            return
        query = select(GithubWorkItem.id).where(
            GithubWorkItem.scope_id == scope_id,
            GithubWorkItem.dispatch_status == "escalated",
            GithubWorkItem.pr_number.is_not(None),
            *(recovery_only_attempt.item_filters() if recovery_only_attempt else ()),
        ).order_by(GithubWorkItem.id).limit(8)
        cursor = self._escalated_merge_cursors.get(scope_id, 0)
        items = (await db.execute(query.where(GithubWorkItem.id > cursor))).scalars().all()
        if not items and cursor:
            items = (await db.execute(query)).scalars().all()
        for item_id in items:
            self._escalated_merge_cursors[scope_id] = item_id
            snapshot = None
            try:
                # A prior claim/notification can roll back and expire all rows.
                scope = await db.get(TeamGithubScope, scope_id, populate_existing=True)
                if scope is None:
                    return
                item = await db.get(GithubWorkItem, item_id, populate_existing=True)
                if (
                    item is None or item.scope_id != scope_id or item.pr_number is None
                    or (recovery_only_attempt is not None
                        and not recovery_only_attempt.matches_item(item))
                ):
                    continue
                snapshot, pr_number = self._state_snapshot(item), int(item.pr_number)
                await self._reconcile_escalated_merge(
                    db, scope, item, client,
                    notify=recovery_only_attempt is None,
                )
            except (httpx.HTTPError, GithubClientResponseError, ValueError) as exc:
                if snapshot is not None:
                    await self._replace_unread_draft_note(db, snapshot, pr_number)
                if isinstance(exc, GithubRateLimited):
                    raise
                # Observation failure is not another implementation failure.
                logger.warning(
                    "Escalated PR merge observation unavailable for work item %s",
                    item_id,
                )

    async def _reconcile_escalated_merge(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        client: GithubClient,
        *,
        notify: bool,
    ) -> None:
        if (
            item.dispatch_status != "escalated"
            or item.attempt_phase != "implementation"
            or not item.dispatch_nonce
            or not item.dispatch_head_ref
            or not item.dispatch_base_ref
            or item.handoff_state is not None
        ):
            return
        # Capture the attempt before external reads. The final claim rejects a
        # concurrent retry, approval, handoff, policy pause, or revision change.
        fields = (
            "id", "scope_id", "dispatch_status", "dispatch_nonce", "pr_number",
            "dispatch_head_ref", "dispatch_base_ref", "owner_slot_id",
            "active_scope_revision", "attempt_phase", "handoff_state",
            "retry_count", "diagnostic_retry_count", "approval_round_count",
            "escalation_reason", "last_verified_sha", "updated_at",
        )
        expected = {field: getattr(item, field) for field in fields}
        scope_fields = ("id", "preset_id", "repo_owner", "repo_name", "github_auth_mode")
        expected_scope = {field: getattr(scope, field) for field in scope_fields}
        enabled_scope = exists(
            select(TeamGithubScope.id)
            .join(AgentTeamPreset, AgentTeamPreset.id == TeamGithubScope.preset_id)
            .where(
                *(getattr(TeamGithubScope, key) == value for key, value in expected_scope.items()),
                TeamGithubScope.enabled.is_(True),
                AgentTeamPreset.autonomy_enabled.is_(True),
            )
        )
        if not await db.scalar(select(enabled_scope)):
            return
        pending_approval = exists(select(GithubApprovalRequest.id).where(
            GithubApprovalRequest.work_item_id == item.id,
            GithubApprovalRequest.status == "pending",
        ))
        if await db.scalar(select(pending_approval)):
            return
        # #1079: an escalated attempt's revision may be active, submitted or exhausted when its PR merges.
        revision = await self._escalated_merge_revision(db, item) if item.active_scope_revision else None
        if item.active_scope_revision and revision is None:
            return
        workspace = None
        lease_snapshot = None
        revision_snapshot = ({column.name: getattr(revision, column.name)
            for column in revision.__table__.columns} if revision is not None else {})
        revision_guard = ()
        if revision is not None:  # the exact revision the decision is made on, whatever its status
            revision_guard = (exists(select(GithubAttemptScopeRevision.id).where(
                GithubAttemptScopeRevision.owner_slot_id == expected["owner_slot_id"],
                *(_same_value(getattr(GithubAttemptScopeRevision, key), value)
                  for key, value in revision_snapshot.items()),
            )),)
        closed_policy_guard = policy_context(item)
        if revision is not None:
            workspace = await db.scalar(select(GithubWorkspace).where(
                GithubWorkspace.id == revision.expected_workspace_id,
                GithubWorkspace.leased_item_id == item.id,
                GithubWorkspace.scope_id == scope.id,
            ))
            if (workspace is not None and workspace.lease_token
                    and github_approval_service.lease_token_matches(
                        workspace.lease_token, revision.expected_lease_token_hash)):
                lease_snapshot = (workspace.id, workspace.lease_token, workspace.leased_at)
        snapshot = self._state_snapshot(item)
        pull = await client.get_pull(scope.repo_owner, scope.repo_name, expected["pr_number"])
        verdict = self._classify_pull(pull)
        if verdict is None:
            await self._replace_unread_draft_note(db, snapshot, expected["pr_number"])
        if verdict == "open":
            if notify and revision is None and expected["active_scope_revision"] == 0:
                await self._consider_escalated_auto_merge(
                    db, scope, item, client, pull, expected=expected,
                    guards=(enabled_scope, ~pending_approval),
                )
            return
        # Only a submitted revision is superseded by a closed PR; an active or exhausted one is left as it is.
        closed_submitted = verdict == "closed_unmerged" and revision is not None and revision.status == "submitted"
        if not closed_submitted and (verdict != "merged" or pull.get("merged") is not True):
            return
        if self._pull_number(pull) != expected["pr_number"]:
            raise ValueError("merged PR number does not match the tracked PR")
        head_sha = self._head_sha(pull)
        if not isinstance(head_sha, str) or re.fullmatch(r"[0-9a-f]{40}", head_sha) is None:
            raise ValueError("merged PR head SHA is unavailable")
        # #1164: a superseded revision never settles by its own head; only an exact active acceptance does.
        submitted_head = None if revision is not None and revision.status == "superseded" else (
            revision.submitted_head_sha if revision is not None else None)
        if revision is not None and head_sha != submitted_head and not (
                verdict == "merged" and await db.scalar(select(exists().where(
                    GithubHeadReview.work_item_id == item.id,
                    GithubHeadReview.dispatch_nonce == expected["dispatch_nonce"],
                    GithubHeadReview.pr_number == expected["pr_number"], GithubHeadReview.head_sha == head_sha,
                    GithubHeadReview.verdict == "accepted", GithubHeadReview.status == "active")))):
            return  # nobody submitted or accepted this head: it stays escalated for the operator (#1038 Q1)
        expected_base = await self.normalize_base_ref(
            scope, client, token=None, base_ref=expected["dispatch_base_ref"]
        )
        self._verify_pull_identity(pull, scope, item, expected_base=expected_base)
        if closed_submitted:
            from app.services.github_coordination_service import hold_code
            if hold_code() or lease_snapshot is None:
                return
            lease_id, lease_token, leased_at = lease_snapshot
            lease_guard = exists(select(GithubWorkspace.id).where(
                GithubWorkspace.id == lease_id, GithubWorkspace.scope_id == expected["scope_id"],
                GithubWorkspace.leased_item_id == expected["id"],
                GithubWorkspace.lease_token == lease_token, GithubWorkspace.leased_at == leased_at,
                GithubWorkspace.enabled.is_(True),
            ))
            no_pause = ~exists(select(GithubOwnerObservationPause.id).where(
                GithubOwnerObservationPause.work_item_id == expected["id"],
                GithubOwnerObservationPause.status.in_(("waiting", "paused"))))
            exact_revision = exists(select(GithubAttemptScopeRevision.id).where(*(
                same_value(getattr(GithubAttemptScopeRevision, key), value) for key, value in revision_snapshot.items())))
            # The second remote read cannot turn a reopened or replaced head into
            # a terminal revision. Its await also precedes the final SQL fence.
            current = await client.get_pull(scope.repo_owner, scope.repo_name, expected["pr_number"])
            current_verdict = self._classify_pull(current)
            if (hold_code() or current_verdict != "closed_unmerged"
                    or self._pull_number(current) != expected["pr_number"]
                    or self._head_sha(current) != head_sha):
                await db.rollback()
                if current_verdict is None:
                    await self._replace_unread_draft_note(db, snapshot, expected["pr_number"])
                return
            self._verify_pull_identity(current, scope, item, expected_base=expected_base)
            claim = await db.execute(update(GithubWorkItem).where(
                *(getattr(GithubWorkItem, key) == value for key, value in expected.items()),
                enabled_scope, ~pending_approval, *revision_guard, lease_guard, no_pause, exact_revision,
                *policy_context_conditions(closed_policy_guard),
            ).values(status_note=(
                f"PR #{expected['pr_number']} closed without merge; submitted revision superseded. "
                "No retry, approval or workspace release was granted."
            )).execution_options(synchronize_session=False))
            if claim.rowcount != 1 or hold_code():
                await db.rollback()
                return
            revision.status = "superseded"
            await self._record_revision_outcome(db, item, revision, "superseded",
                source="github_verification_service._reconcile_escalated_merge")
            await db.flush()
            revision_snapshot["status"] = "superseded"
            final = await db.execute(update(GithubWorkItem).where(
                *(getattr(GithubWorkItem, key) == value for key, value in expected.items()),
                enabled_scope, ~pending_approval, lease_guard, no_pause,
                *policy_context_conditions(closed_policy_guard),
                exists(select(GithubAttemptScopeRevision.id).where(*(
                    same_value(getattr(GithubAttemptScopeRevision, key), value)
                    for key, value in revision_snapshot.items()))),
            ).values(updated_at=GithubWorkItem.updated_at).execution_options(synchronize_session=False))
            if final.rowcount != 1 or hold_code():
                await db.rollback()
                return
            await db.commit()
            return
        claim = await db.execute(update(GithubWorkItem).where(
            *(getattr(GithubWorkItem, key) == value for key, value in expected.items()),
            enabled_scope, ~pending_approval, *revision_guard,
        ).values(updated_at=GithubWorkItem.updated_at).execution_options(synchronize_session=False))
        if claim.rowcount != 1:
            await db.rollback()
            await db.refresh(scope)
            await db.refresh(item)
            return
        await self._mark_merged_with_fact(
            db, item, pull, source="github_verification_service._reconcile_escalated_merge")
        if revision is not None and revision_snapshot["status"] in ("active", "submitted"):
            revision.status = "completed"  # an exhausted revision stays exhausted (#1038 Q2)
            revision.completed_at = datetime.utcnow()
            await self._record_revision_outcome(
                db, item, revision, "completed",
                source="github_verification_service._reconcile_escalated_merge")
        from app.services import factory_audit_service as _audit
        await _audit.record_merged_settlement(
            db, item_id=item.id, revision_id=revision.id if revision is not None else None,
            reason=("pr_merged_while_escalated" if revision is None
                    else f"pr_merged_while_escalated_with_{revision_snapshot['status']}_revision"),
            source="github_verification_service._reconcile_escalated_merge")
        await db.commit()
        if notify:
            await self._notify_blocker_merged(db, scope, item)

    async def _settled_diagnostic_revision(
        self, db: AsyncSession, item: GithubWorkItem
    ) -> GithubAttemptScopeRevision | None:
        """The newest revision of this attempt when it is a completed diagnostic one that produced the item's escalation."""
        newest = await db.scalar(
            select(GithubAttemptScopeRevision).where(
                GithubAttemptScopeRevision.work_item_id == item.id,
                GithubAttemptScopeRevision.dispatch_nonce == item.dispatch_nonce,
            ).order_by(GithubAttemptScopeRevision.revision.desc()).limit(1)
            .execution_options(populate_existing=True)
        )
        if (
            newest is None or newest.phase != "diagnostic" or newest.status != "completed"
            or not item.escalation_reason
            or newest.originating_escalation_reason != item.escalation_reason
            or not isinstance(newest.evidence, dict)
            or not isinstance(newest.evidence.get("diagnostic_completion"), dict)
        ):
            return None
        return newest

    async def _consider_escalated_auto_merge(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        client: GithubClient,
        pull: dict,
        *,
        expected: dict,
        guards: tuple,
    ) -> None:
        """An accepted, ready, unheld, unchanged PR on an escalated item: say why it is not merged, or reopen it.

        Only an item that is escalated because of a settled diagnostic revision can return to ``ready_for_review``,
        and only through a conditional update. The unchanged auto-merge path then applies every gate: the hold label,
        the reviewer's acceptance of the exact head, the Leader approval, the daily cap and the green checks.
        """
        if scope.merge_policy != "auto" or item.issue_type != "code":
            return
        if self._pull_number(pull) != expected["pr_number"]:
            return
        expected_base = await self.normalize_base_ref(
            scope, client, token=None, base_ref=expected["dispatch_base_ref"])
        try:
            self._verify_pull_identity(pull, scope, item, expected_base=expected_base)
        except ValueError:
            return  # not this attempt's PR: nothing here is offered for automatic merge
        head = self._head_sha(pull)
        if not isinstance(head, str) or re.fullmatch(r"[0-9a-f]{40}", head) is None:
            return
        if self._draft_readiness_note(item, pull) is not None:
            return
        identity = (item.pr_number, item.dispatch_nonce, item.scope_id)
        if await self._acceptance_note(db, scope, item, pull, identity) is not None:
            return
        if await self._review_hold_note(scope, item, client, pull) is not None:
            return
        reason = item.escalation_reason or "escalation_reason_missing"  # a legacy empty row (#1139)
        settled = await self._settled_diagnostic_revision(db, item)
        if settled is None:
            await self._record_escalated_not_fired(
                db, scope, item, expected, guards,
                self._not_fired("item_not_eligible", f"escalated: {reason}", head),
                f"Auto-merge not available: the item is escalated ({reason}); a human merges this PR. "
                f"[item_not_eligible: escalated: {reason}]",
            )
            return
        reopened = settled.evidence.get("auto_merge_reopened")
        if head != item.last_verified_sha or (
            isinstance(reopened, dict) and reopened.get("head_sha") == head
        ):
            return  # changed since it was verified, or already given back once at this head
        if await self._approval_gate_reason(db, scope, item, identity) is not None:
            return
        used, cap = await self._auto_merge_usage(db, scope)
        if used >= cap:
            detail = f"{used} of {cap} automatic merges in the last 24 hours"
            await self._record_escalated_not_fired(
                db, scope, item, expected, guards,
                self._not_fired("auto_merge_cap_reached", detail, head),
                f"Auto-merge budget exhausted; PR is ready for human merge. [auto_merge_cap_reached: {detail}]",
            )
            return
        from app.services.github_coordination_service import hold_code
        if hold_code():
            return
        no_pause = ~exists(select(GithubOwnerObservationPause.id).where(
            GithubOwnerObservationPause.work_item_id == expected["id"],
            GithubOwnerObservationPause.status.in_(("waiting", "paused"))))
        still_settled = exists(select(GithubAttemptScopeRevision.id).where(
            GithubAttemptScopeRevision.id == settled.id,
            GithubAttemptScopeRevision.status == "completed",
            GithubAttemptScopeRevision.phase == "diagnostic",
        ))
        evidence = dict(settled.evidence)
        evidence["auto_merge_reopened"] = {"head_sha": head}
        # The final conditional write: every identity field is unchanged, and so is the head the checks read.
        claim = await db.execute(update(GithubWorkItem).where(
            *(getattr(GithubWorkItem, key) == value for key, value in expected.items()),
            GithubWorkItem.last_verified_sha == head,
            *guards, no_pause, still_settled,
        ).values(
            dispatch_status="ready_for_review",
            escalation_reason=None,
            status_note=(
                f"Settled diagnostic escalation given back to automatic merge at {head[:8]}; "
                "every merge gate still applies."
            ),
            updated_at=datetime.utcnow(),
        ).execution_options(synchronize_session=False))
        if claim.rowcount != 1 or hold_code():
            await db.rollback()
            await db.refresh(scope)
            await db.refresh(item)
            return
        marker = await db.execute(update(GithubAttemptScopeRevision).where(
            GithubAttemptScopeRevision.id == settled.id,
            GithubAttemptScopeRevision.status == "completed",
        ).values(evidence=evidence).execution_options(synchronize_session=False))
        if marker.rowcount != 1:
            await db.rollback()
            await db.refresh(scope)
            await db.refresh(item)
            return
        await db.commit()
        await db.refresh(item)

    async def _record_escalated_not_fired(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        expected: dict,
        guards: tuple,
        not_fired: dict,
        note: str,
    ) -> None:
        """Record the reason on an escalated item and send one Leader notice and one operator notice."""
        if item.status_note == note:
            return  # already recorded for this state; later polls stay silent
        try:
            claim = await db.execute(update(GithubWorkItem).where(
                *(getattr(GithubWorkItem, key) == value for key, value in expected.items()),
                *guards,
            ).values(status_note=note).execution_options(synchronize_session=False))
            if claim.rowcount != 1:
                await db.rollback()
                await db.refresh(scope)
                await db.refresh(item)
                return
            await self._add_operator_not_fired(db, scope, item, not_fired)
            # The Leader's notice commits last, so the note and both notices persist together or not at all.
            await agent_mail_service.send_broadcast(
                db,
                audience_type="work_item",
                audience_id=str(item.id),
                subject=f"Auto-merge did not fire: issue #{item.issue_number}",
                body_markdown=(
                    f"PR #{item.pr_number} for issue #{item.issue_number} is accepted but was not merged "
                    f"automatically: {not_fired['code']} ({not_fired['detail']}). "
                    "It needs a manual merge under the configured policy."
                ),
                payload={
                    "kind": "github_auto_merge_not_fired", "work_item_id": item.id,
                    "pr_number": item.pr_number, "reason": not_fired["code"], "detail": not_fired["detail"],
                    "head_sha": not_fired["head_sha"],
                },
                delivery_key=(
                    f"auto-merge-not-fired:{item.id}:{item.pr_number}:{not_fired['head_sha']}:"
                    f"{not_fired['code']}:{not_fired['detail']}:leader"
                ),
            )
        except BaseException:
            await db.rollback()
            raise
        await db.refresh(item)

    async def _settle_merged_revision(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem, client: GithubClient, *,
        statuses: tuple[str, ...], item_statuses: tuple[str, ...] = ("dispatched", "verifying"),
        source: str = "github_verification_service._settle_merged_revision",
    ) -> None:
        """Record a merge on an item whose round does not otherwise read its PR: an unacknowledged amendment stopped
        it, or its active revision is not submitted yet (#1078).

        Only a merged PR changes dispatch state. A validated different head can
        discard a stale CI warning. ``statuses`` limits which revisions this caller
        may settle, and ``item_statuses`` on which items: a stopped item can already
        be past verification (#3649). A failed read is isolated to the item.
        """
        item_state = inspect(item)
        (item_id,) = item_state.identity  # ORM identity remains available after rollback.
        settlement_started = False
        snapshot, pr_number = None, None

        def mark_settlement_started() -> None:
            nonlocal settlement_started
            settlement_started = True

        try:
            if item_state.expired_attributes:
                await db.refresh(item)
            if inspect(scope).expired_attributes:
                await db.refresh(scope)
            snapshot = self._state_snapshot(item)
            _, nonce, revision_number, status, phase = snapshot
            pr_number, base_ref = item.pr_number, item.dispatch_base_ref
            if status not in item_statuses or revision_number <= 0 or pr_number is None:
                return
            owner, repo = scope.repo_owner, scope.repo_name
            # The current revision by number, in one of the caller's states (#1080: a completed one too).
            revision = await db.scalar(select(GithubAttemptScopeRevision).where(
                GithubAttemptScopeRevision.work_item_id == item_id,
                GithubAttemptScopeRevision.dispatch_nonce == nonce,
                GithubAttemptScopeRevision.revision == revision_number,
            ).execution_options(populate_existing=True))
            if (revision is None or revision.status not in statuses or revision.phase != "implementation"
                    or phase != revision.phase):
                return
            pull = await client.get_pull(owner, repo, int(pr_number))
            verdict = self._classify_pull(pull)
            if verdict != "merged" or pull.get("merged") is not True:
                head = self._head_sha(pull)
                if required_ci_attention.stale_for_head(item, head):
                    await self._verify_settled_pull(scope, item, client, pull)
                    settlement_started = True
                    await self._clear_stale_ci_signal(db, scope, item, head)
                if verdict is None:
                    await self._replace_unread_draft_note(db, snapshot, int(pr_number))
                return
            expected_base = await self.normalize_base_ref(
                scope, client, token=None, base_ref=base_ref)
            self._verify_pull_identity(pull, scope, item, expected_base=expected_base)
            await self._settle_merged_submitted(
                db, scope, item, client, revision, pull, source=source, before_write=mark_settlement_started)
        except TerminalRevisionContextChanged as caught_error:
            await recover_session(db, caught_error, discard=True)
            logger.info("Terminal attempt changed; no merge transition recorded")
        except Exception as caught_error:
            # A failed observation can leave unrelated poll writes in a usable transaction.
            await recover_session(db, caught_error, discard=settlement_started)
            if snapshot is not None and pr_number is not None and isinstance(
                    caught_error, (httpx.HTTPError, GithubClientResponseError, ValueError)):
                await self._replace_unread_draft_note(db, snapshot, int(pr_number))
            logger.warning("Merged-PR check failed for work item %s; the item stays as it is", item_id,
                           exc_info=True)
            for row in (scope, item):
                state = inspect(row)
                if state.persistent and state.expired_attributes:
                    await db.refresh(row)

    async def _settled_revision(
        self, db: AsyncSession, item: GithubWorkItem,
    ) -> GithubAttemptScopeRevision | None:
        """The positively settled implementation revision an item is still on, if it is one.

        Positive settlement completes the revision and leaves the item on it. Such an item waits for its PR to
        merge, so it is not inconsistent. Any other state is.
        """
        if (item.dispatch_status not in ("verifying", "ready_for_review", "awaiting_human_review")
                or item.active_scope_revision <= 0 or item.pr_number is None):
            return None
        revision = (
            await db.execute(
                select(GithubAttemptScopeRevision)
                .where(
                    GithubAttemptScopeRevision.work_item_id == item.id,
                    GithubAttemptScopeRevision.dispatch_nonce == item.dispatch_nonce,
                    GithubAttemptScopeRevision.revision == item.active_scope_revision,
                )
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if (
            revision is None
            or revision.status != "completed"
            or revision.phase != "implementation"
            or item.attempt_phase != revision.phase
            or revision.completed_at is None
            or not revision.submitted_head_sha
        ):
            return None
        return revision

    @staticmethod
    def _state_snapshot(item: GithubWorkItem) -> tuple:
        return (item.id, item.dispatch_nonce, item.active_scope_revision, item.dispatch_status, item.attempt_phase)

    @staticmethod
    async def _refresh_expired_observation_item(db: AsyncSession, item: GithubWorkItem) -> None:
        # Refresh only expired fields so unrelated pending updates survive.
        expired = sorted(inspect(item).expired_attributes)
        if expired:
            await db.refresh(item, attribute_names=expired)

    def _log_inconsistent_once(
        self, item: GithubWorkItem | None, reason: str | None = None, *, snapshot: tuple | None = None,
    ) -> None:
        """Log one warning per (item, attempt, revision, status, phase). A snapshot survives a rollback."""
        snapshot = snapshot or self._state_snapshot(item)
        self.skipped_item_ids.add(snapshot[0])  # every poll, even when the log line is already written
        key = (*snapshot, reason is not None)
        if key in self._logged_inconsistent:
            return
        self._logged_inconsistent.add(key)
        logger.warning(
            "Skipping continuation verification for work item %s: %s (logged once for this state)",
            snapshot[0], reason or "active continuation revision is inconsistent",
        )

    async def _observe_settled_revision(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        client: GithubClient,
        revision: GithubAttemptScopeRevision,
    ) -> None:
        """A positively settled revision waits for its PR: record a merge, escalate a closed PR, promote an open one.

        Failed PR reads wait for the next poll. Failed check reads are reported
        for the observed head. A valid PR identity and current attempt, scope,
        and revision are required before writing a promotion.
        """
        await self._refresh_expired_observation_item(db, item)
        pr_number = item.pr_number
        if pr_number is None:
            return
        snapshot = self._state_snapshot(item)  # a rollback expires the item
        try:
            pull = await client.get_pull(scope.repo_owner, scope.repo_name, int(pr_number))
            verdict = self._classify_pull(pull)
            if verdict == "merged" and pull.get("merged") is True:
                await self._verify_settled_pull(scope, item, client, pull)
                await self._settle_merged_submitted(
                    db, scope, item, client, revision, pull,
                    source="github_verification_service._observe_settled_revision")
            elif verdict == "closed_unmerged":
                await self._escalate_settled_closed(db, scope, item, client, revision)
            elif verdict == "open":
                await self._promote_settled_revision(db, scope, item, client, revision, pull)
            elif verdict is None:
                await self._replace_unread_draft_note(db, snapshot, int(pr_number))
        except TerminalRevisionContextChanged:
            raise  # the caller rolls back and records that the attempt changed
        except GithubRateLimited:
            raise
        except GithubCheckObservationError:
            raise
        except (httpx.HTTPError, GithubClientResponseError):
            # An unreadable or uninterpretable GitHub response is a failed read: nothing is logged, and only a text
            # that says "is draft" is replaced, because the PR state is not known now.
            await db.rollback()
            await db.refresh(scope)
            await self._replace_unread_draft_note(db, snapshot, int(pr_number))
        except ValueError as exc:
            await db.rollback()
            await db.refresh(scope)
            await self._replace_unread_draft_note(db, snapshot, int(pr_number))
            self._log_inconsistent_once(None, f"a PR response failed the identity check ({exc})", snapshot=snapshot)

    async def _superseded_revision(
        self, db: AsyncSession, item: GithubWorkItem,
    ) -> GithubAttemptScopeRevision | None:
        """The superseded implementation revision an item with an open-PR candidate is still on, if it is one (#972).

        A Leader settlement of a negative review ends the submitted revision as superseded and leaves the item
        'dispatched' with no owner acknowledgement. The owner can then push a head that the reviewer accepts, but
        no amendment is left to carry it. Any other shape, a handoff included, is not this one.
        """
        if (item.dispatch_status not in ("dispatched", "verifying", "ready_for_review", "awaiting_human_review")
                or item.issue_type != "code" or item.active_scope_revision <= 0 or item.pr_number is None
                or item.handoff_state is not None):
            return None
        revision = (
            await db.execute(
                select(GithubAttemptScopeRevision)
                .where(
                    GithubAttemptScopeRevision.work_item_id == item.id,
                    GithubAttemptScopeRevision.dispatch_nonce == item.dispatch_nonce,
                    GithubAttemptScopeRevision.revision == item.active_scope_revision,
                )
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if (revision is None or revision.status != "superseded" or revision.phase != "implementation"
                or item.attempt_phase != revision.phase):
            return None
        return revision

    async def _observe_superseded_revision(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem, client: GithubClient,
    ) -> None:
        """An open PR on a superseded revision: promote it on an exact-head acceptance, or say why not (#972).

        A superseded revision alone grants nothing. The promotion needs a current verifier's active acceptance of
        the exact PR head, every required check green, and the PR ready, and then runs the same fenced path as a
        settled revision, so the hold label, the Leader approval, the cap, the hold and pause codes and the merge
        policy all apply unchanged. A promoted item is then carried by this observer too, because the stopped round
        would otherwise skip it. A merged or closed PR keeps its current handling.
        Everything here is contained to this item; a failed GitHub read changes nothing but an old "is draft" text.
        """
        await self._refresh_expired_observation_item(db, item)
        snapshot, pr_number = self._state_snapshot(item), item.pr_number  # a rollback expires the item
        try:
            revision = await self._superseded_revision(db, item)
            if revision is None:
                return
            await self._refresh_expired_observation_item(db, item)
            pr_number = item.pr_number
            if pr_number is None:
                return
            if item.dispatch_status in ("ready_for_review", "awaiting_human_review"):
                await self._process_review_item(db, scope, item, client, superseded_ok=True)
                return
            pull = await client.get_pull(scope.repo_owner, scope.repo_name, int(pr_number))
            verdict = self._classify_pull(pull)
            if verdict == "open":
                await self._promote_settled_revision(db, scope, item, client, revision, pull)
            elif verdict is None:
                await self._replace_unread_draft_note(db, snapshot, int(pr_number))
        except TerminalRevisionContextChanged:
            await db.rollback()
            await db.refresh(scope)
            logger.info("Terminal attempt changed; no promotion recorded")
        except GithubRateLimited:
            raise
        except GithubCheckObservationError:
            raise
        except (httpx.HTTPError, GithubClientResponseError):
            await db.rollback()
            await db.refresh(scope)
            if pr_number is not None:
                await self._replace_unread_draft_note(db, snapshot, int(pr_number))
        except ValueError as exc:
            await db.rollback()
            await db.refresh(scope)
            if pr_number is not None:
                await self._replace_unread_draft_note(db, snapshot, int(pr_number))
            self._log_inconsistent_once(None, f"a PR response failed the identity check ({exc})", snapshot=snapshot)
        except Exception as caught_error:
            await recover_session(db, caught_error, discard=True)
            logger.warning("Superseded-revision check failed for work item %s; the item stays as it is",
                           snapshot[0], exc_info=True)
            await db.refresh(scope)

    @staticmethod
    async def _replace_unread_draft_note(db: AsyncSession, snapshot: tuple, pr_number: int) -> None:
        """After a failed GitHub read, do not go on saying that the PR is a draft (#3649)."""
        item_id, nonce, revision, status, phase = snapshot
        current = (
            GithubWorkItem.id == item_id, GithubWorkItem.dispatch_nonce == nonce,
            GithubWorkItem.active_scope_revision == revision, GithubWorkItem.dispatch_status == status,
            GithubWorkItem.attempt_phase == phase, GithubWorkItem.pr_number == pr_number,
        )
        note = await db.scalar(select(GithubWorkItem.status_note).where(*current))
        draft = _draft_note(pr_number)
        if not note or not note.startswith(draft):
            return
        await db.execute(update(GithubWorkItem).where(*current, GithubWorkItem.status_note == note).values(
            status_note=f"PR #{pr_number}: a GitHub read failed, so its current state is not known. "
                        "It is read again at the next poll." + note[len(draft):],
            updated_at=datetime.utcnow()).execution_options(synchronize_session=False))
        await db.commit()

    async def _promote_settled_revision(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        client: GithubClient,
        revision: GithubAttemptScopeRevision,
        pull: dict,
    ) -> None:
        """An open PR on a positively settled revision: promote it like any verified item, or say why not (#957).

        Settlement completes the revision and leaves the item 'verifying'. Nothing else would read its checks or
        move it to ready_for_review, so an accepted, green, ready and unheld PR never reached the auto-merge gates.
        The promotion needs the PR head to be the settled head, an active acceptance of that exact head from a
        current verifier, and every required check green. Then the existing promotion runs, with no revision
        because this one is already completed, and every merge gate and policy applies unchanged: the auto policy
        goes on to the merge gates, the human policy stops at ready_for_review and never merges.
        When one condition fails the reason is recorded as the item's note, written only when it changes. No retry
        is charged, no status changes and no revision is touched.
        """
        await self._verify_settled_pull(scope, item, client, pull)  # a ValueError is logged once by the caller
        head = self._head_sha(pull)
        if not isinstance(head, str) or not head:
            return
        if await self._escalate_settled_base_conflict(db, scope, item, client, revision, pull):
            return
        # A superseded revision (#972) is promoted on the exact-head acceptance alone: it records no submitted head to
        # compare with, and it grants no authority of its own. Its row must stay exactly as it was read.
        superseded = revision.status == "superseded"
        label = "Superseded" if superseded else "Settled"
        # What the decision rests on is captured before any awaited read and compared again under the terminal
        # writer, so a context withdrawn while GitHub was awaited is never promoted.
        item_before = {name: getattr(item, name) for name in _SETTLEMENT_ITEM_IDENTITY}
        scope_before = {name: getattr(scope, name) for name in _SETTLEMENT_SCOPE_IDENTITY}
        revision_before = {column.name: getattr(revision, column.name) for column in revision.__table__.columns}
        reason = None
        changed_settled_head = not superseded and head != revision.submitted_head_sha
        checks_readable = False
        if changed_settled_head:
            reason = (f"Settled revision not promoted: the PR head {head[:7]} is not the settled head "
                      f"{str(revision.submitted_head_sha)[:7]}. "
                      "A fresh approved scope amendment and owner acknowledgement are required.")
        else:
            from app.services import github_head_acceptance_service as acceptance

            acceptance_note = await acceptance.gate_note(db, scope, item, head)
            if acceptance_note is not None:
                reason = f"{label} revision not promoted: {acceptance_note}"
            else:
                green = await self._head_is_green(scope, client, head, item=item)
                checks_readable = True
                if not green:
                    failed_statuses = await self._failed_commit_statuses(scope, client, head)
                    reason = (
                        f"{label} revision not promoted: commit status failed at {head[:7]}: "
                        f"{', '.join(failed_statuses)}." if failed_statuses else
                        f"{label} revision not promoted: the required checks are not all green at {head[:7]}.")
                elif superseded:
                    refusal = await self._capture_superseded_fence(db, scope, item, head)
                    if isinstance(refusal, str):
                        reason = f"Superseded revision not promoted: {refusal}"
        context = (item_before, scope_before, revision_before)
        if reason is not None:
            await self._record_settled_note(
                db, scope, item, revision, context, reason, head=head, checks_readable=checks_readable,
                reverify=changed_settled_head)
            return
        policy_guard = policy_context(item)
        if not await claim_policy_context(db, item, policy_guard):
            return
        await db.commit()  # No write stays open while GitHub answers (#3266). The fence below compares again.
        fresh = await client.get_pull(scope.repo_owner, scope.repo_name, int(item.pr_number))
        if not await self._validate_polled_pull_identity(
            db, scope, item, client, fresh, retry_status=item.dispatch_status,
            fence=lambda: self._fence_settled_context(db, scope, item, revision, context),
        ):
            return
        fresh_head = self._head_sha(fresh)
        if fresh_head != head:
            await self._record_settled_note(
                db, scope, item, revision, context, "Head changed before readiness; verifying the current head.",
                head=fresh_head)
            return
        readiness_note = self._draft_readiness_note(item, fresh)
        if readiness_note is not None:
            await self._record_settled_note(
                db, scope, item, revision, context, readiness_note, head=head, checks_readable=True,
                last_verified=head)
            return
        # No network call from here to the commit: the writer is held only for the compare and the write.
        watched_head = item.verification_head_sha
        if not await claim_policy_context(db, item, policy_guard):
            raise TerminalRevisionContextChanged("terminal_revision_context_changed")
        await self._fence_settled_context(db, scope, item, revision, context)
        if item.verification_head_sha not in (watched_head, head):
            raise TerminalRevisionContextChanged("terminal_revision_context_changed")
        if superseded:
            if revision.status != "superseded" or item.handoff_state is not None:
                raise TerminalRevisionContextChanged("terminal_revision_context_changed")
        elif revision.status != "completed" or revision.completed_at is None or revision.submitted_head_sha != head:
            raise TerminalRevisionContextChanged("terminal_revision_context_changed")
        required_ci_attention.note_readable(item)
        item.last_verified_sha = head
        item.dispatch_status = "ready_for_review"
        item.status_note = f"PR #{item.pr_number} is ready for review."
        item.updated_at = datetime.utcnow()
        if scope.merge_policy == "human":
            await self._notify_code_pr_ready_for_review(db, item)
        await db.commit()
        await self._process_review_item(db, scope, item, client, pull=fresh, superseded_ok=superseded)

    @staticmethod
    def _has_base_conflict(pull: dict) -> bool:
        return pull.get("mergeable") is False and pull.get("mergeable_state") == "dirty"

    async def _escalate_settled_base_conflict(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem, client: GithubClient,
        revision: GithubAttemptScopeRevision, pull: dict,
    ) -> bool:
        """Offer a bounded recovery from a confirmed conflict on the completed head."""
        reason = "integration_update_conflict"
        head = self._head_sha(pull)
        if (not self._has_base_conflict(pull) or revision.status != "completed"
                or not head or head != revision.submitted_head_sha
                or not scope.continuation_enabled or reason not in continuation_reasons(scope)
                or not await github_approval_service.amendment_count_limits_reached(db, item, scope)):
            return False
        context = (
            {name: getattr(item, name) for name in _SETTLEMENT_ITEM_IDENTITY},
            {name: getattr(scope, name) for name in _SETTLEMENT_SCOPE_IDENTITY},
            {column.name: getattr(revision, column.name) for column in revision.__table__.columns},
        )
        try:
            attempt, owner, _, _ = await github_approval_service.healthy_scope_context(db, item, scope)
            if owner.id != revision.owner_member_id or owner.team_slot_id != revision.owner_slot_id:
                return True
            fresh = await client.get_pull(scope.repo_owner, scope.repo_name, int(item.pr_number))
            verdict = self._classify_pull(fresh)
            if verdict is None:
                await self._replace_unread_draft_note(db, self._state_snapshot(item), int(item.pr_number))
            if (verdict != "open" or self._head_sha(fresh) != head
                    or not self._has_base_conflict(fresh)):
                return True
            await self._verify_settled_pull(scope, item, client, fresh)
            await github_approval_service.claim_healthy_scope_context(db, attempt)
        except GithubApprovalError:
            return True
        await self._fence_settled_context(db, scope, item, revision, context)
        await db.refresh(scope, with_for_update=True)
        if (not scope.continuation_enabled or reason not in continuation_reasons(scope)
                or not await github_approval_service.amendment_count_limits_reached(db, item, scope)):
            await db.rollback()
            return True
        await github_dispatch_service.escalate_without_notification(db, item, "integration_update_conflict",
            "The settled PR conflicts with its base and the amendment limit is reached. Request a bounded "
            "integration continuation within the approved paths, then obtain fresh exact-head review.")
        return True

    async def _fence_settled_context(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem,
        revision: GithubAttemptScopeRevision, context: tuple,
    ) -> None:
        """Take the terminal writer and compare the item, scope and revision with what the decision rested on.

        No network call may sit between this and the write that follows. A lost fence raises, so nothing is written.
        """
        item_before, scope_before, revision_before = context
        await lock_terminal_transition(db, item)
        await db.refresh(item)
        await db.refresh(scope)
        await db.refresh(revision)
        if ({name: getattr(item, name) for name in _SETTLEMENT_ITEM_IDENTITY} != item_before
                or {name: getattr(scope, name) for name in _SETTLEMENT_SCOPE_IDENTITY} != scope_before
                or {column.name: getattr(revision, column.name) for column in revision.__table__.columns}
                != revision_before):
            raise TerminalRevisionContextChanged("terminal_revision_context_changed")

    async def _record_settled_note(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem,
        revision: GithubAttemptScopeRevision, context: tuple, note: str, *, last_verified: str | None = None,
        head: str | None = None, checks_readable: bool = False, reverify: bool = False,
    ) -> None:
        """Record why a settled revision was not promoted, only under the fence and only when it changes.

        A note written after an awaited read would otherwise overwrite the note of a new attempt that replaced
        the item meanwhile.
        """
        clear_signal = (
            (checks_readable and item.checks_unavailable_since is not None)
            or required_ci_attention.stale_for_head(item, head)
        )
        status_changed = reverify and item.dispatch_status != "verifying"
        if (item.status_note == note and (last_verified is None or item.last_verified_sha == last_verified)
                and not clear_signal and not status_changed):
            return
        watched_head = item.verification_head_sha
        await self._fence_settled_context(db, scope, item, revision, context)
        if item.verification_head_sha not in (watched_head, head):
            raise TerminalRevisionContextChanged("terminal_revision_context_changed")
        if checks_readable or required_ci_attention.stale_for_head(item, head):
            required_ci_attention.note_readable(item)
        if reverify:
            item.dispatch_status = "verifying"
        if last_verified is not None:
            item.last_verified_sha = last_verified
        item.status_note = note
        item.updated_at = datetime.utcnow()
        await db.commit()

    @staticmethod
    async def _settled_snapshot(db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem) -> dict | None:
        """The settled revision row, every column, and the scope's enabled flag as they stand now, or ``None``.

        Taken before any awaited read of an operation, so the operation keeps the identity it began with. Only an
        item that has a scoped revision row has one; read as plain columns, never through the identity map.
        """
        if not item.active_scope_revision:
            return None
        row = (await db.execute(
            select(GithubAttemptScopeRevision.__table__).where(
                GithubAttemptScopeRevision.work_item_id == item.id,
                GithubAttemptScopeRevision.dispatch_nonce == item.dispatch_nonce,
                GithubAttemptScopeRevision.revision == item.active_scope_revision)
        )).mappings().first()
        if row is None:
            return None
        enabled = await db.scalar(select(TeamGithubScope.enabled).where(TeamGithubScope.id == scope.id))
        return {"row": dict(row), "enabled": enabled}

    @staticmethod
    async def _settled_context_note(db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem,
                                    head: str, expected: dict | None, *, superseded_ok: bool = False) -> str | None:
        """Why a merge must not go ahead because the settlement or the scope it rested on changed, or ``None``.

        ``expected`` is the snapshot the operation began with. The row is read again, fresh and column by column,
        so a change another connection committed while GitHub was awaited is seen: any column that differs from the
        snapshot blocks, so no changed field can slip through. The row must also still be completed with its
        completion time, an implementation row must carry the very head being merged (a row that began as a settled
        diagnostic restored the baseline and is not compared with the head), and the scope must still be enabled.
        """
        if expected is None:
            return None
        began = expected["row"]
        row = (await db.execute(
            select(GithubAttemptScopeRevision.__table__).where(GithubAttemptScopeRevision.id == began["id"])
        )).mappings().first()
        enabled = await db.scalar(select(TeamGithubScope.enabled).where(TeamGithubScope.id == scope.id))
        if superseded_ok and began["status"] == "superseded" and began["phase"] == "implementation":
            # #972: only the superseded-revision observer asks for this. Its promotion rests on the exact-head
            # acceptance, which the merge gates read again; here the row has to be the very one the promotion saw,
            # and the scope must still be enabled. Any other operation still treats a superseded row as withdrawn.
            ended = row is not None and dict(row) == began and row["status"] == "superseded"
        else:
            ended = (row is not None and dict(row) == began and row["status"] == "completed"
                     and row["completed_at"] is not None
                     and not (began["phase"] == "implementation" and row["submitted_head_sha"] != head))
        if not ended or enabled is not True or enabled != expected["enabled"]:
            return ("Auto-merge blocked: the settled revision or the scope changed since promotion; "
                    "verifying the current state.")
        return None

    @staticmethod
    def _require_pull_shape(pull: object) -> None:
        """Translate a malformed PR response into the identity ValueError before anything reads into it.

        The fields the identity check reads must have the shape GitHub documents: the response, its base and
        head, and their repo objects are objects, and the author is an object. Anything else is a malformed
        response, not a programming error.
        """
        if not isinstance(pull, dict):
            raise ValueError("the PR response is not an object")
        for key in ("base", "head"):
            side = pull.get(key)
            if side is not None and not isinstance(side, dict):
                raise ValueError(f"the PR response has a malformed {key}")
            if isinstance(side, dict) and side.get("repo") is not None and not isinstance(side["repo"], dict):
                raise ValueError(f"the PR response has a malformed {key} repository")
        if pull.get("user") is not None and not isinstance(pull["user"], dict):
            raise ValueError("the PR response has a malformed author")

    async def _verify_settled_pull(
        self, scope: TeamGithubScope, item: GithubWorkItem, client: GithubClient, pull: dict,
    ) -> None:
        """The PR response must be this item's PR in this scope and base; otherwise ValueError."""
        self._require_pull_shape(pull)
        if self._pull_number(pull) != item.pr_number:
            raise ValueError("the PR number does not match the tracked PR")
        expected_base = await self.normalize_base_ref(scope, client, token=None, base_ref=item.dispatch_base_ref)
        self._verify_pull_identity(pull, scope, item, expected_base=expected_base)

    async def _escalate_settled_closed(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        client: GithubClient,
        revision: GithubAttemptScopeRevision,
    ) -> None:
        """A settled revision's PR closed without a merge: escalate, fenced like the merge.

        What the decision rests on is captured before the awaited read. The PR is read again and must still be
        this PR, closed without a merge, and pass the identity check. Then the terminal writer is taken and the
        captured item, scope and revision must be unchanged, so a lost fence changes nothing.
        """
        item_before = {name: getattr(item, name) for name in _SETTLEMENT_ITEM_IDENTITY}
        scope_before = {name: getattr(scope, name) for name in _SETTLEMENT_SCOPE_IDENTITY}
        revision_before = {column.name: getattr(revision, column.name) for column in revision.__table__.columns}
        pr_number = item.pr_number
        current = await client.get_pull(scope.repo_owner, scope.repo_name, int(pr_number))
        verdict = self._classify_pull(current)
        if verdict is None:
            await self._replace_unread_draft_note(db, self._state_snapshot(item), int(pr_number))
        if verdict != "closed_unmerged" or self._pull_number(current) != pr_number:
            return  # the next poll reads the new state
        await self._verify_settled_pull(scope, item, client, current)
        await lock_terminal_transition(db, item)
        await db.refresh(item)
        await db.refresh(scope)
        await db.refresh(revision)
        if ({name: getattr(item, name) for name in _SETTLEMENT_ITEM_IDENTITY} != item_before
                or {name: getattr(scope, name) for name in _SETTLEMENT_SCOPE_IDENTITY} != scope_before
                or {column.name: getattr(revision, column.name) for column in revision.__table__.columns} != revision_before
                or revision.status != "completed"):
            raise TerminalRevisionContextChanged("terminal_revision_context_changed")
        await github_dispatch_service.escalate_without_notification(
            db, item, "pr_closed_unmerged", f"PR #{pr_number} was closed without being merged.")

    async def _settle_merged_submitted(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        client: GithubClient,
        revision: GithubAttemptScopeRevision,
        pull: dict,
        *,
        source: str,
        before_write: Callable[[], None] | None = None,
    ) -> None:
        """A PR merged while a revision is active, submitted or positively settled: settle only at a head someone
        submitted or accepted.

        The merged head must equal the revision's submitted head or the head of an active accepted review; an active
        revision has no submitted head, so only an accepted review authorizes it (#1078). Then an active or submitted
        revision completes (a settled one already is, and keeps its status, its time and its one outcome record), the
        item is merged and one merged_settlement audit event names the state it settled from. Any other merged head escalates with a note naming
        both heads and records no merge; a settled revision stays as it was. Everything the decision rests on is captured before the awaited reads.
        The PR is read again and must pass the full identity check; then the terminal writer is taken and the
        captured item, scope and exact revision must still be what they were, so BOTH outcomes are fenced and a
        lost fence changes nothing. The verified final response is the one that is recorded.
        """
        head = self._head_sha(pull)
        if not isinstance(head, str) or not head:
            raise ValueError("merged PR head SHA is unavailable")
        if self._pull_number(pull) != item.pr_number:
            raise ValueError("merged PR number does not match the tracked PR")
        item_before = {name: getattr(item, name) for name in _SETTLEMENT_ITEM_IDENTITY}
        scope_before = {name: getattr(scope, name) for name in _SETTLEMENT_SCOPE_IDENTITY}
        revision_before = {column.name: getattr(revision, column.name) for column in revision.__table__.columns}
        item_id, pr_number, nonce, base_ref = item.id, item.pr_number, item.dispatch_nonce, item.dispatch_base_ref
        current = await client.get_pull(scope.repo_owner, scope.repo_name, int(pr_number))
        if self._classify_pull(current) is None:
            await self._replace_unread_draft_note(db, self._state_snapshot(item), int(pr_number))
        if revision_before["status"] == "completed":  # a settled revision: a malformed shape is a ValueError
            self._require_pull_shape(current)
        if (self._classify_pull(current) != "merged" or self._pull_number(current) != pr_number
                or self._head_sha(current) != head):
            return  # the next poll reads the new state
        try:
            expected_base = await self.normalize_base_ref(scope, client, token=None, base_ref=base_ref)
            self._verify_pull_identity(current, scope, item, expected_base=expected_base)
        except ValueError as exc:
            logger.warning("Merged PR #%s for work item %s failed the identity check on its final read (%s); "
                           "nothing was settled", pr_number, item_id, exc)
            return
        # The terminal writer first: it claims the loaded item identity, and nothing else can commit until this
        # transaction ends. Then the context the decision was made on must be unchanged.
        if before_write is not None:
            before_write()
        await lock_terminal_transition(db, item)
        await db.refresh(item)
        await db.refresh(scope)
        await db.refresh(revision)
        if ({name: getattr(item, name) for name in _SETTLEMENT_ITEM_IDENTITY} != item_before
                or {name: getattr(scope, name) for name in _SETTLEMENT_SCOPE_IDENTITY} != scope_before
                or {column.name: getattr(revision, column.name) for column in revision.__table__.columns} != revision_before
                or revision.status not in ("active", "submitted", "completed")):
            raise TerminalRevisionContextChanged("terminal_revision_context_changed")
        settled = revision.status == "completed"
        authorized = head == revision.submitted_head_sha or bool(await db.scalar(select(exists().where(
            GithubHeadReview.work_item_id == item_id, GithubHeadReview.dispatch_nonce == nonce,
            GithubHeadReview.pr_number == pr_number, GithubHeadReview.head_sha == head,
            GithubHeadReview.verdict == "accepted", GithubHeadReview.status == "active"))))
        outcome = "completed" if authorized else "superseded"
        # A settled revision is only fenced here: its status and time stay exactly as the settlement left them.
        values = (
            {"status": "completed"} if settled
            else {"status": outcome, "completed_at": datetime.utcnow()} if authorized else {"status": outcome}
        )
        claim = await db.execute(update(GithubAttemptScopeRevision).where(
            GithubAttemptScopeRevision.id == revision.id,
            GithubAttemptScopeRevision.work_item_id == item_id,
            GithubAttemptScopeRevision.dispatch_nonce == nonce,
            GithubAttemptScopeRevision.revision == item.active_scope_revision,
            GithubAttemptScopeRevision.status == revision_before["status"],
        ).values(**values).execution_options(synchronize_session=False))
        if claim.rowcount != 1:
            raise TerminalRevisionContextChanged("terminal_revision_context_changed")
        await db.refresh(revision)
        if not settled:
            await self._record_revision_outcome(db, item, revision, outcome, source=source)
        if not authorized:
            await github_dispatch_service.escalate_without_notification(
                db, item, "continuation_invalid_state",
                f"PR #{pr_number} merged at head {head}, which is not "
                + (f"the submitted revision head {revision_before['submitted_head_sha']}"
                   if revision_before["submitted_head_sha"] else "a submitted head (the revision was still active)")
                + " or an accepted head; no merge was recorded. An operator must review and finalize this item.")
            return
        await self._mark_merged_with_fact(db, item, current, source=source)
        from app.services import factory_audit_service as _audit
        await _audit.record_merged_settlement(
            db, item_id=item_id, revision_id=revision.id,
            reason=f"pr_merged_with_{revision_before['status']}_revision", source=source)
        await db.commit()
        await self._notify_blocker_merged(db, scope, item)

    async def _escalated_merge_revision(
        self, db: AsyncSession, item: GithubWorkItem,
    ) -> GithubAttemptScopeRevision | None:
        """The escalated attempt's current implementation revision when a merge may settle it (#1079).

        Unlike the active-revision lookup, an exhausted revision is returned too, and so is a superseded one (#1164:
        cancelled through the Leader's tool while escalated). A superseded revision has no submitted head, so it
        settles only by an active acceptance of the merged head. Any other status is not returned.
        """
        revision = await db.scalar(select(GithubAttemptScopeRevision).where(
            GithubAttemptScopeRevision.work_item_id == item.id,
            GithubAttemptScopeRevision.dispatch_nonce == item.dispatch_nonce,
            GithubAttemptScopeRevision.revision == item.active_scope_revision,
        ).execution_options(populate_existing=True))
        if (revision is None or revision.phase != "implementation" or item.attempt_phase != revision.phase
                or revision.status not in ("active", "submitted", "exhausted", "superseded")):
            return None
        return revision

    async def _active_scope_revision(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
    ) -> GithubAttemptScopeRevision | None:
        if item.active_scope_revision == 0:
            return None
        revision = (
            await db.execute(
                select(GithubAttemptScopeRevision)
                .where(
                    GithubAttemptScopeRevision.work_item_id == item.id,
                    GithubAttemptScopeRevision.dispatch_nonce == item.dispatch_nonce,
                    GithubAttemptScopeRevision.revision
                    == item.active_scope_revision,
                )
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if (
            revision is None
            or item.attempt_phase != revision.phase
            or revision.phase not in {"implementation", "diagnostic"}
            or revision.status not in {"active", "submitted"}
        ):
            return None
        return revision

    @staticmethod
    def _diagnostic_check_evidence(checks: list[dict]) -> list[dict]:
        fields = (
            "id", "name", "status", "conclusion", "html_url", "details_url",
            "evidence_source", "workflow_run_id", "run_attempt",
        )
        return [
            {field: check.get(field) for field in fields if check.get(field) is not None}
            for check in checks
        ]

    @staticmethod
    def _diagnostic_status_evidence(status: dict) -> list[dict]:
        fields = ("context", "state", "target_url", "description")
        return [
            {field: context.get(field) for field in fields if context.get(field) is not None}
            for context in status.get("statuses") or []
            if isinstance(context, dict)
        ]

    async def _claim_current_diagnostic_context(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        revision: GithubAttemptScopeRevision,
        *, policy_guard: tuple | None = None,
    ) -> bool:
        current_revision = exists(
            select(GithubAttemptScopeRevision.id).where(
                GithubAttemptScopeRevision.id == revision.id,
                GithubAttemptScopeRevision.work_item_id == item.id,
                GithubAttemptScopeRevision.dispatch_nonce == revision.dispatch_nonce,
                GithubAttemptScopeRevision.revision == revision.revision,
                GithubAttemptScopeRevision.owner_slot_id == revision.owner_slot_id,
                GithubAttemptScopeRevision.phase == "diagnostic",
                GithubAttemptScopeRevision.status == "active",
            )
        )
        claim = await db.execute(
            update(GithubWorkItem)
            .where(
                GithubWorkItem.id == item.id,
                GithubWorkItem.dispatch_status == "dispatched",
                GithubWorkItem.dispatch_nonce == revision.dispatch_nonce,
                GithubWorkItem.owner_slot_id == revision.owner_slot_id,
                GithubWorkItem.active_scope_revision == revision.revision,
                GithubWorkItem.attempt_phase == "diagnostic",
                current_revision,
                *(policy_context_conditions(policy_guard) if policy_guard is not None else ()),
            )
            .values(updated_at=GithubWorkItem.updated_at)
            .execution_options(synchronize_session=False)
        )
        if claim.rowcount == 1:
            return True
        await db.rollback()
        return False

    async def _observe_diagnostic_checks(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        revision: GithubAttemptScopeRevision,
        client: GithubClient,
    ) -> None:
        policy_guard = policy_context(item)
        policy = effective_policy(item, scope)
        pull = await client.get_pull(
            scope.repo_owner,
            scope.repo_name,
            int(item.pr_number),
        )
        try:
            if item.dispatch_base_ref is None:
                raise ValueError("prepared dispatch base is missing")
            expected_base = await self.normalize_base_ref(
                scope,
                client,
                token=None,
                base_ref=item.dispatch_base_ref,
            )
            self._verify_pull_identity(
                pull,
                scope,
                item,
                expected_base=expected_base,
            )
        except ValueError as exc:
            if not await self._claim_current_diagnostic_context(db, item, revision, policy_guard=policy_guard):
                return
            revision.status = "exhausted"
            await github_dispatch_service.escalate(
                db,
                item,
                "continuation_pr_identity_invalid",
                f"Diagnostic PR identity verification failed: {exc}",
            )
            await db.commit()
            return

        verdict = self._classify_pull(pull)
        if verdict == "merged":
            if not await self._claim_current_diagnostic_context(db, item, revision, policy_guard=policy_guard):
                return
            revision.status = "completed"
            revision.completed_at = datetime.utcnow()
            await self._mark_merged_with_fact(
                db, item, pull, source="github_verification_service._observe_diagnostic_checks")
            await self._record_revision_outcome(
                db, item, revision, "completed",
                source="github_verification_service._observe_diagnostic_checks")
            await db.commit()
            await self._notify_blocker_merged(db, scope, item)
            return
        if verdict != "open":
            if not await self._claim_current_diagnostic_context(db, item, revision, policy_guard=policy_guard):
                return
            revision.status = "superseded"
            await self._record_revision_outcome(
                db, item, revision, "superseded",
                source="github_verification_service._observe_diagnostic_checks")
            await github_dispatch_service.escalate_without_notification(
                db,
                item,
                "pr_closed_unmerged",
                f"PR #{item.pr_number} was closed without being merged.",
            )
            return

        head_sha = self._head_sha(pull)
        if not head_sha:
            if not await self._claim_current_diagnostic_context(db, item, revision, policy_guard=policy_guard):
                return
            revision.status = "exhausted"
            await github_dispatch_service.escalate(
                db,
                item,
                "continuation_pr_identity_invalid",
                "Diagnostic PR head is missing.",
            )
            await db.commit()
            return
        if not await self._clear_stale_ci_signal(db, scope, item, head_sha):
            return
        checks = await observe_tracked_checks(db, scope, item, client, head_sha, policy)
        signal = "check_runs"
        evidence_rows = self._diagnostic_check_evidence(checks)
        checks = check_runs_for_policy(policy, checks, head_sha)
        if checks:
            pending = [
                check
                for check in checks
                if check.get("status") != "completed"
                or check.get("conclusion") is None
            ]
            failed = [
                check
                for check in checks
                if check not in pending
                and check.get("conclusion") not in _SUCCESS_CONCLUSIONS | _INCONCLUSIVE_CONCLUSIONS
            ]
            inconclusive = [check for check in checks
                            if check.get("conclusion") in _INCONCLUSIVE_CONCLUSIONS]
            blockers = required_check_blockers(policy, checks, head_sha)
            state = "red" if failed else "pending" if pending or blockers or inconclusive else "green"
        elif policy.required_checks:
            state = "pending"
            evidence_rows = [{"name": check.name, "state": "missing"}
                             for check in policy.required_checks]
        else:
            combined = await client.get_combined_status_for_ref(
                scope.repo_owner,
                scope.repo_name,
                head_sha,
            )
            signal = "combined_status"
            evidence_rows = self._diagnostic_status_evidence(combined)
            combined_state = combined.get("state")
            if combined_state in _STATUS_FAILURE_STATES:
                state = "red"
            elif combined_state in _STATUS_SUCCESS_STATES and evidence_rows:
                state = "green"
            else:
                state = "pending"

        if not await self._claim_current_diagnostic_context(db, item, revision, policy_guard=policy_guard):
            return

        required_ci_attention.note_readable(item)
        envelope = dict(revision.evidence) if isinstance(revision.evidence, dict) else {}
        observations = dict(envelope.get("diagnostic_observations") or {})
        observation = {
            "head_sha": head_sha,
            "signal": signal,
            "state": state,
            "checks": evidence_rows,
        }
        if observations.get(head_sha) != observation:
            observations[head_sha] = observation
            envelope["version"] = 1
            envelope["diagnostic_observations"] = observations
            revision.evidence = envelope

        if state == "pending":
            inconclusive_rows = [row for row in checks
                if row.get("conclusion") in _INCONCLUSIVE_CONCLUSIONS]
            item.status_note = ("Diagnostic checks inconclusive: " + ", ".join(
                f"{row.get('name', 'unnamed')} ({row['conclusion']})" for row in inconclusive_rows)
                + ". No failed-head charge; required CI remains blocked."
                if inconclusive_rows else "Diagnostic checks are still running.")
            item.updated_at = datetime.utcnow()
            await db.commit()
            return
        if state == "green":
            item.status_note = (
                "Diagnostic checks are green; restore the baseline tree before completion."
            )
            item.updated_at = datetime.utcnow()
            await db.commit()
            return
        await db.flush()
        await self._record_diagnostic_failure(
            db,
            scope,
            item,
            revision,
            head_sha,
        )

    async def _record_diagnostic_failure(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        revision: GithubAttemptScopeRevision,
        head_sha: str,
    ) -> None:
        await db.refresh(item)
        await db.refresh(revision)
        if (
            item.dispatch_status != "dispatched"
            or item.active_scope_revision != revision.revision
            or item.dispatch_nonce != revision.dispatch_nonce
            or item.attempt_phase != "diagnostic"
            or revision.phase != "diagnostic"
            or revision.status != "active"
        ):
            raise ContinuationCompletionError("stale_continuation_context")
        if item.diagnostic_last_verified_sha != head_sha:
            total_failed_heads = int(
                (
                    await db.execute(
                        select(
                            func.coalesce(
                                func.sum(GithubAttemptScopeRevision.failed_head_count),
                                0,
                            )
                        ).where(
                            GithubAttemptScopeRevision.work_item_id == item.id,
                            GithubAttemptScopeRevision.dispatch_nonce
                            == item.dispatch_nonce,
                        )
                    )
                ).scalar_one()
            )
            revision.failed_head_count += 1
            revision.last_failed_head_sha = head_sha
            item.diagnostic_retry_count += 1
            # C12: diagnostic retry evidence, in the charge's transaction.
            from app.services import factory_audit_service as _audit
            await _audit.record_retry_charge(
                db, item_id=item.id, scope_id=item.scope_id, revision_id=revision.id,
                retry_class="diagnostic", counter_value=item.diagnostic_retry_count,
                reason_code="diagnostic_failed_head",
                source="github_verification_service._record_diagnostic_failure")
            item.diagnostic_last_verified_sha = head_sha
            item.status_note = "Diagnostic checks produced failure evidence."
            item.updated_at = datetime.utcnow()
            exhausted = (
                revision.failed_head_count >= revision.max_failed_heads
                or total_failed_heads + 1 >= scope.max_continuation_failed_heads
            )
            if exhausted:
                revision.status = "exhausted"
                await github_dispatch_service.escalate(
                    db,
                    item,
                    "continuation_budget_exhausted",
                    (
                        "Diagnostic failed-head budget was exhausted. Stop further "
                        "diagnostic iteration, restore the exact baseline, and report "
                        "`diagnostic_completed`."
                    ),
                )
        await db.commit()  # A known head too: the caller's claim must not stay open for the next item (#3266).
        await self._notify_diagnostic_failure(db, item, revision, head_sha)

    async def _repair_exhausted_diagnostic_notifications(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        recovery_only_attempt: GithubRecoveryOnlyAttempt | None = None,
    ) -> None:
        rows = (
            await db.execute(
                select(GithubWorkItem, GithubAttemptScopeRevision)
                .join(
                    GithubAttemptScopeRevision,
                    (GithubAttemptScopeRevision.work_item_id == GithubWorkItem.id)
                    & (
                        GithubAttemptScopeRevision.dispatch_nonce
                        == GithubWorkItem.dispatch_nonce
                    )
                    & (
                        GithubAttemptScopeRevision.revision
                        == GithubWorkItem.active_scope_revision
                    ),
                )
                .where(
                    GithubWorkItem.scope_id == scope.id,
                    GithubWorkItem.dispatch_status == "escalated",
                    GithubWorkItem.escalation_reason
                    == "continuation_budget_exhausted",
                    GithubWorkItem.attempt_phase == "diagnostic",
                    GithubAttemptScopeRevision.phase == "diagnostic",
                    GithubAttemptScopeRevision.status == "exhausted",
                    GithubAttemptScopeRevision.last_failed_head_sha.is_not(None),
                    *(recovery_only_attempt.item_filters() if recovery_only_attempt else ()),
                )
            )
        ).all()
        for item, revision in rows:
            await self._notify_diagnostic_failure(
                db,
                item,
                revision,
                str(revision.last_failed_head_sha),
            )

    async def _notify_diagnostic_failure(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        revision: GithubAttemptScopeRevision,
        head_sha: str,
    ) -> None:
        restoration_required = (
            revision.status == "exhausted"
            and item.dispatch_status == "escalated"
            and item.escalation_reason == "continuation_budget_exhausted"
        )
        await github_dispatch_service.notify_owner(
            db,
            item,
            subject=(
                "Diagnostic budget exhausted; restore baseline"
                if restoration_required
                else "Diagnostic checks produced evidence"
            ),
            body_markdown=(
                (
                    "Stop further diagnostic iteration. The failed-head budget "
                    "is exhausted. Revert any temporary diagnostic changes, "
                    "restore the exact baseline, and report `diagnostic_completed` "
                    "with the authenticated owner session."
                )
                if restoration_required
                else (
                    f"Diagnostic checks failed for issue #{item.issue_number} / "
                    f"PR #{item.pr_number} at head {head_sha}."
                )
            ),
            payload={
                "kind": (
                    "github_dispatch_diagnostic_restoration_required"
                    if restoration_required
                    else "github_dispatch_diagnostic_check_failed"
                ),
                "work_item_id": item.id,
                "pr_number": item.pr_number,
                "head_sha": head_sha,
                "scope_revision": revision.revision,
                "diagnostic_retry_count": item.diagnostic_retry_count,
                "revision_failed_head_count": revision.failed_head_count,
            },
            delivery_key=(
                f"github-diagnostic:{revision.id}:restoration-required"
                if restoration_required
                else f"github-diagnostic:{revision.id}:check-failure:{head_sha}"
            ),
        )

    async def _preset_slots(
        self, db: AsyncSession, scope: TeamGithubScope
    ) -> list[AgentTeamSlot]:
        return (
            await db.execute(
                select(AgentTeamSlot)
                .where(AgentTeamSlot.preset_id == scope.preset_id)
                .order_by(AgentTeamSlot.position, AgentTeamSlot.id)
            )
        ).scalars().all()

    async def _notify_blocker_merged(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
    ) -> None:
        if configured_recovery_only_attempt() is not None:
            return
        try:
            slots = await self._preset_slots(db, scope)
            await github_dispatch_service.notify_blocker_merged(
                db, scope, item, slots
            )
            await db.commit()
        except Exception as caught_error:
            await recover_session(db, caught_error, discard=True)
            logger.exception(
                "Failed to send blocker-merged notification for work item %s",
                item.id,
            )

    async def _completion_head_is_current(self, db, scope, item, client, head_sha, *, revision=None):
        """Check remote identity again after fetching checks, before publishing a handoff."""
        current = await client.get_pull(scope.repo_owner, scope.repo_name, int(item.pr_number))
        verdict = self._classify_pull(current)
        if verdict is None:
            await self._replace_unread_draft_note(db, self._state_snapshot(item), int(item.pr_number))
        if verdict != "open":
            return False
        current_head = self._head_sha(current)
        if current_head != head_sha:
            if required_ci_attention.stale_for_head(item, current_head):
                try:
                    await self._verify_settled_pull(scope, item, client, current)
                except ValueError:
                    return False
                await self._clear_stale_ci_signal(db, scope, item, current_head)
            return False  # The next normal poll handles a changed or closed pull.
        return await self._validate_polled_pull_identity(db, scope, item, client, current,
            retry_status=item.dispatch_status, revision=revision)

    @staticmethod
    async def _record_deferred_ci_observation(db, context, previous_note):
        """Explain a deferred poll without overwriting a newer attempt or observation."""
        from app.services.github_coordination_service import hold_code

        if context is None or previous_note == _CI_OBSERVATION_DEFERRED or hold_code():
            return
        try:
            await db.execute(update(GithubWorkItem).where(
                *github_ci_watch_service.conditions(context),
                _same_value(GithubWorkItem.status_note, previous_note),
            ).values(status_note=_CI_OBSERVATION_DEFERRED).execution_options(synchronize_session=False))
            await db.commit()
        except OperationalError as error:
            # A contended observation can also prevent this note from being written.
            await recover_session(db, error)

    async def _verify_item(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        client: GithubClient,
        *,
        revision: GithubAttemptScopeRevision | None = None,
    ) -> None:
        ci_context = await github_ci_watch_service.capture(db, scope, item)
        policy_guard = policy_context(item)
        policy = effective_policy(item, scope)
        pull = await client.get_pull(scope.repo_owner, scope.repo_name, int(item.pr_number))
        if not await self._validate_polled_pull_identity(
            db,
            scope,
            item,
            client,
            pull,
            retry_status="dispatched",
            revision=revision,
        ):
            return
        verdict = self._classify_pull(pull)
        if verdict not in ("open", "merged"):  # A merge is a fact, and its own step compares the item.
            await self._claim_polled_context(db, item, revision)
        if verdict is None:
            note = f"PR #{item.pr_number} returned a state Albiex Synth City cannot classify."
            await self._record_product_verification_failure(
                db,
                scope,
                item,
                self._head_sha(pull) if revision is not None else None,
                note,
                subject="GitHub verification could not classify the PR",
                body_markdown=note,
                payload={
                    "kind": "github_dispatch_pr_unclassifiable",
                    "work_item_id": item.id,
                    "pr_number": item.pr_number,
                    "pull_state": pull.get("state"),
                },
                retry_status="dispatched",
                revision=revision,
            )
            return
        if verdict == "merged":
            if revision is not None and revision.status == "submitted" and revision.phase == "implementation":
                await self._settle_merged_submitted(
                    db, scope, item, client, revision, pull,
                    source="github_verification_service._verify_item")
                return
            if revision is not None:
                revision.status = "completed"
                revision.completed_at = datetime.utcnow()
                await self._record_revision_outcome(
                    db, item, revision, "completed",
                    source="github_verification_service._verify_item")
            await self._mark_merged_with_fact(db, item, pull, source="github_verification_service._verify_item")
            await db.commit()
            await self._notify_blocker_merged(db, scope, item)
            return
        if verdict == "closed_unmerged":
            if revision is not None:
                revision.status = "superseded"
                await self._record_revision_outcome(
                    db, item, revision, "superseded",
                    source="github_verification_service._verify_item")
            await github_dispatch_service.escalate_without_notification(
                db,
                item,
                "pr_closed_unmerged",
                f"PR #{item.pr_number} was closed without being merged.",
            )
            return

        head_sha = self._head_sha(pull)
        if not await self._clear_stale_ci_signal(db, scope, item, head_sha):
            return
        await self._claim_polled_context(db, item, revision)
        if revision is not None and not await self._submitted_head_is_current(
            db,
            item,
            revision,
            head_sha,
        ):
            return

        if (
            item.verification_head_sha != head_sha
            or item.verification_started_at is None
        ):
            # Existing rows inherit their last pre-upgrade activity once. A new
            # observed head gets a full grace period; polling never renews it.
            if item.verification_head_sha is None:
                started_at = item.updated_at or item.created_at or datetime.utcnow()
            else:
                started_at = datetime.utcnow()
            item.verification_head_sha = head_sha
            item.verification_started_at = started_at
        await db.commit()
        if not await self._refresh_initial_path_readiness(db, scope, item, pull, client):
            return
        checks = await observe_tracked_checks(db, scope, item, client, head_sha or "", policy)
        if ci_context is not None and policy.required_checks and not await self._completion_head_is_current(
                db, scope, item, client, head_sha, revision=revision):
            return
        await self._claim_polled_context(db, item, revision, policy_guard)
        if ci_context is not None:
            ci_context["verification_head_sha"] = item.verification_head_sha
        previous_note = item.status_note
        owner_notice_sent = await github_ci_watch_service.observe(
            db, scope, item, head_sha, checks, policy, context=ci_context)
        if owner_notice_sent is None:
            await self._record_deferred_ci_observation(db, ci_context, previous_note)
            return  # The observation fence changed or its database snapshot was contended.
        required_ci_attention.note_readable(item)
        blockers = required_check_blockers(policy, checks, head_sha)
        gated_checks = check_runs_for_policy(policy, checks, head_sha)
        advisory_note = ""
        if policy.required_checks and head_sha:
            advisory_note = self._non_required_failure_note(checks, gated_checks, head_sha)
        if advisory_note:
            await github_dispatch_service.notify_owner(
                db, item, subject="Non-blocking GitHub check failures",
                body_markdown=f"PR #{item.pr_number} on head {head_sha}. {advisory_note}",
                payload={"kind": "github_dispatch_advisory_checks", "work_item_id": item.id,
                         "pr_number": item.pr_number, "head_sha": head_sha},
                delivery_key=(f"advisory-checks:{item.id}:{item.dispatch_nonce}:{head_sha}:"
                              f"{sha256(advisory_note.encode()).hexdigest()}"),
            )
        await self._claim_polled_context(db, item, revision, policy_guard)  # A notice or the watch can commit.
        advisory = f" {advisory_note}" if advisory_note else ""
        if not checks and not policy.required_checks:
            if await self._process_combined_status(
                db,
                scope,
                item,
                client,
                pull,
                revision=revision,
                policy_guard=policy_guard,
            ):
                return
            await self._handle_no_check_signal(
                db,
                scope,
                item,
                head_sha,
                revision=revision,
            )
            return

        pending = [
            check
            for check in gated_checks
            if check.get("status") != "completed" or check.get("conclusion") is None
        ]
        failed = [
            check
            for check in gated_checks
            if check not in pending
            and check.get("conclusion") not in _SUCCESS_CONCLUSIONS | _INCONCLUSIVE_CONCLUSIONS
        ]
        if failed:
            await self._record_product_verification_failure(
                db,
                scope,
                item,
                head_sha,
                self._failed_check_note(failed) + advisory,
                owner_notice_sent=owner_notice_sent,
                subject="GitHub checks failed",
                body_markdown=(
                    f"GitHub checks failed for issue #{item.issue_number} / "
                    f"PR #{item.pr_number}.\n\n{self._failed_check_note(failed)}"
                ),
                payload={
                    "kind": "github_dispatch_check_failed",
                    "work_item_id": item.id,
                    "pr_number": item.pr_number,
                },
                retry_status="dispatched",
                revision=revision,
            )
            return
        inconclusive = [check for check in gated_checks
                        if check.get("conclusion") in _INCONCLUSIVE_CONCLUSIONS]
        if inconclusive:
            names = ", ".join(f"{check.get('name') or check.get('id')} ({check['conclusion']})"
                              for check in inconclusive)
            item.status_note = (
                f"GitHub checks inconclusive: {names}. Required CI remains blocked; "
                "no product failed head was charged." + advisory
            )
            item.updated_at = datetime.utcnow()
            await db.commit()
            return
        if pending:
            item.status_note = "GitHub checks are still running." + advisory
            item.updated_at = datetime.utcnow()
            await db.commit()
            return
        if blockers:
            item.status_note = "Required GitHub checks blocked: " + "; ".join(blockers) + advisory
            item.updated_at = datetime.utcnow()
            await db.commit()
            return
        if gated_checks and all(check.get("conclusion") in _SUCCESS_CONCLUSIONS for check in gated_checks):
            await self._promote_verified_item(
                db,
                scope,
                item,
                client,
                pull,
                head_sha,
                revision=revision,
                policy_guard=policy_guard,
                advisory=advisory,
            )

    @staticmethod
    def _non_required_failure_note(checks: list[dict], gated_checks: list[dict],
                                   head_sha: str | None) -> str:
        gated_ids = {id(check) for check in gated_checks}
        names = sorted({str(check.get("name") or check.get("id") or "unnamed check")
                        for check in checks
                        if id(check) not in gated_ids and check.get("head_sha") == head_sha
                        and check.get("status") == "completed" and check.get("conclusion") is not None
                        and check["conclusion"] not in _SUCCESS_CONCLUSIONS | _INCONCLUSIVE_CONCLUSIONS})
        return f"Non-required GitHub checks failed ({', '.join(names)}). They are non-blocking." if names else ""

    async def _process_review_item(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        client: GithubClient,
        pull: dict | None = None,
        *,
        superseded_ok: bool = False,
    ) -> None:
        # Before any awaited read: the merge boundary compares the settled revision with this, not with its state then.
        settled_began = await self._settled_snapshot(db, scope, item)
        fence = None
        if superseded_ok:
            began = {name: getattr(item, name) for name in _MERGE_FENCE_NOTE_IDENTITY}
            fence = await self._capture_superseded_fence(db, scope, item)
            if isinstance(fence, str):  # a refusal: say why once and stop
                if item.status_note != fence:
                    await self._record_fenced_note(db, item, began, fence)
                return
        ci_context = await github_ci_watch_service.capture(db, scope, item)
        pull = pull or await client.get_pull(scope.repo_owner, scope.repo_name, int(item.pr_number))
        if not await self._validate_polled_pull_identity(
            db,
            scope,
            item,
            client,
            pull,
            retry_status=item.dispatch_status,
        ):
            return
        verdict = self._classify_pull(pull)
        if verdict is None:
            note = f"PR #{item.pr_number} returned a state Albiex Synth City cannot classify."
            await self._record_failed_verification_attempt(
                db,
                scope,
                item,
                None,
                note,
                subject="GitHub review could not classify the PR",
                body_markdown=note,
                payload={
                    "kind": "github_dispatch_pr_unclassifiable",
                    "work_item_id": item.id,
                    "pr_number": item.pr_number,
                    "pull_state": pull.get("state"),
                },
                retry_status=item.dispatch_status,
            )
            return
        if verdict == "merged":
            await self._mark_merged_with_fact(
                db, item, pull, source="github_verification_service._process_review_item")
            await db.commit()
            await self._notify_blocker_merged(db, scope, item)
            return
        if verdict == "closed_unmerged":
            await github_dispatch_service.escalate_without_notification(
                db,
                item,
                "pr_closed_unmerged",
                f"PR #{item.pr_number} was closed without being merged.",
            )
            return
        current_head = self._head_sha(pull)
        settled_snapshot = settled_began["row"] if settled_began is not None else None
        if (current_head and settled_snapshot and settled_snapshot["status"] == "completed"
                and (settled_snapshot["submitted_head_sha"] != current_head or self._has_base_conflict(pull))):
            settled = await self._settled_revision(db, item)
            if settled is not None:
                if settled_snapshot["submitted_head_sha"] != current_head:
                    await self._promote_settled_revision(db, scope, item, client, settled, pull)
                    return
                if await self._escalate_settled_base_conflict(db, scope, item, client, settled, pull):
                    return
        if not await self._clear_stale_ci_signal(db, scope, item, current_head):
            return
        if item.issue_type == "code" and scope.merge_policy == "human":
            if not current_head or current_head != item.last_verified_sha:
                scoped_completion = item.active_scope_revision > 0
                note = (
                    "The PR head changed after scoped completion; request a new "
                    "approved continuation before verifying the changed head."
                    if scoped_completion
                    else "The PR head changed since review readiness; verifying "
                    "the current head before requesting fresh human review."
                )
                notice_context = (
                    item.dispatch_nonce, item.owner_slot_id, item.pr_number,
                    item.active_scope_revision,
                )
                now = datetime.utcnow()
                claimed = await db.execute(
                    update(GithubWorkItem)
                    .where(
                        GithubWorkItem.id == item.id,
                        GithubWorkItem.scope_id == scope.id,
                        GithubWorkItem.dispatch_status == item.dispatch_status,
                        GithubWorkItem.dispatch_status.in_(
                            ("ready_for_review", "awaiting_human_review")
                        ),
                        GithubWorkItem.dispatch_nonce == item.dispatch_nonce,
                        GithubWorkItem.owner_slot_id == item.owner_slot_id,
                        GithubWorkItem.pr_number == item.pr_number,
                        GithubWorkItem.active_scope_revision == item.active_scope_revision,
                        GithubWorkItem.last_verified_sha == item.last_verified_sha,
                        exists(select(TeamGithubScope.id).where(
                            TeamGithubScope.id == scope.id,
                            TeamGithubScope.merge_policy == "human",
                        )),
                    )
                    .values(
                        dispatch_status="escalated" if scoped_completion else "verifying",
                        escalation_reason="plan_blocked" if scoped_completion else None,
                        recovery_escalated_at=now if scoped_completion else None,
                        status_note=note,
                        updated_at=now,
                    )
                    .execution_options(synchronize_session=False)
                )
                if claimed.rowcount != 1:
                    await db.rollback()
                    await db.refresh(item)
                    return
                await db.commit()
                await db.refresh(item)
                if scoped_completion and item.dispatch_status == "escalated" and (
                    item.dispatch_nonce, item.owner_slot_id, item.pr_number,
                    item.active_scope_revision,
                ) == notice_context:
                    await github_dispatch_service.notify_owner(
                        db, item,
                        subject="Changed PR head requires scoped approval",
                        body_markdown=note,
                        payload={
                            "kind": "github_review_head_requires_continuation",
                            "work_item_id": item.id,
                            "pr_number": item.pr_number,
                            "scope_revision": notice_context[3],
                            "head_sha": current_head,
                        },
                    )
                    await db.commit()
            elif (policy := effective_policy(item, scope)).required_checks:
                # Human review can remain open across reruns. Keep its check view
                # current in the normal monitor, without polling from UI reads.
                checks = await observe_tracked_checks(db, scope, item, client, current_head, policy)
                if ci_context is not None and not await self._completion_head_is_current(
                        db, scope, item, client, current_head):
                    return
                observed = await github_ci_watch_service.observe(db, scope, item, current_head, checks,
                    effective_policy(item, scope), context=ci_context)
                if observed is not None:
                    required_ci_attention.note_readable(item)
            return
        if item.issue_type == "design" or scope.merge_policy != "auto":
            return
        if item.status_note and item.status_note.startswith(_HUMAN_MERGE_NOTE_PREFIXES):
            cleared_note = await self._cleared_fallback_note(db, scope, item, client, pull)
            if cleared_note is None:
                return
            item.status_note = cleared_note
            item.merge_wait_head_sha = None
            item.merge_wait_started_at = None
            item.updated_at = datetime.utcnow()
            await db.commit()
        readiness_note = self._draft_readiness_note(item, pull)
        if readiness_note is not None:
            await self._record_readiness_hold(db, item, readiness_note)
            return
        hold_note = await self._review_hold_note(scope, item, client, pull)
        if hold_note is not None:
            await self._record_readiness_hold(db, item, hold_note)
            return
        # The operation's identity, captured once: a fact for another PR or attempt cannot authorize it later.
        acceptance_identity = (item.pr_number, item.dispatch_nonce, item.scope_id)
        acceptance_note = await self._acceptance_note(db, scope, item, pull, acceptance_identity)
        if acceptance_note is not None:
            await self._record_readiness_hold(db, item, acceptance_note)
            return
        approval_reason = await self._approval_gate_reason(db, scope, item, acceptance_identity)
        if approval_reason is not None:
            await self._fallback_to_human_merge(
                db,
                item,
                "Auto-merge blocked: distinct current-round leader approval is "
                f"required ({approval_reason}).",
            )
            return
        used, cap = await self._auto_merge_usage(db, scope)
        if used >= cap:
            detail = f"{used} of {cap} automatic merges in the last 24 hours"
            not_fired = self._not_fired("auto_merge_cap_reached", detail, self._head_sha(pull))
            await self._fallback_to_human_merge(
                db,
                item,
                f"Auto-merge budget exhausted; PR is ready for human merge. [auto_merge_cap_reached: {detail}]",
                not_fired=not_fired,
                scope=scope,
            )
            return
        if not current_head or current_head != item.last_verified_sha:
            item.dispatch_status = "verifying"
            item.status_note = "Head changed since promotion; re-verifying before auto-merge."
            item.updated_at = datetime.utcnow()
            await db.commit()
            return
        if await self._wait_for_merge_checks(db, scope, item, client, current_head):
            return
        merge_state = pull.get("mergeable_state")
        # The exact-head checks below decide whether an "unstable" PR can proceed.
        if merge_state == "blocked":
            await self._record_transient_merge_failure(
                db,
                scope,
                item,
                f"mergeable_state={merge_state}",
            )
            return
        if not await self._head_is_green(scope, client, current_head, item=item):
            # Preserve the wait bound if another check started during this read.
            if await self._wait_for_merge_checks(db, scope, item, client, current_head):
                return
            failed_statuses = await self._failed_commit_statuses(scope, client, current_head)
            item.dispatch_status = "verifying"
            item.status_note = (
                f"Auto-merge did not fire: commit status failed on head {current_head}: "
                f"{', '.join(failed_statuses)}. Re-verifying before auto-merge."
                if failed_statuses else
                "Head changed or is no longer green since promotion; re-verifying "
                "before auto-merge."
            )
            item.updated_at = datetime.utcnow()
            await db.commit()
            return
        restored_ack = restored_fence = restored_note_context = None
        if item.ack_approval_round != item.approval_round_count:
            # An older round is valid only with the live proof of a restored acknowledgement (#3115, #3649).
            restored_note_context = {name: getattr(item, name) for name in (*_MERGE_FENCE_ITEM, "status_note")}
            restored_ack, reason = await github_approval_service.earlier_ack_conditions(db, item, scope)
            if restored_ack is not None:
                restored_fence = await self._restored_merge_fence(db, scope, item, current_head, restored_ack)
            if restored_fence is None:
                await self._record_restored_proof_hold(db, scope, item, restored_note_context,
                    reason or "the exact-head acceptance could not be verified")
                return
        initial_context = None
        initial_fence = None
        initial_paths = None
        initial_base = None
        if item.active_scope_revision == 0:
            initial_context = {name: getattr(item, name) for name in (
                *_MERGE_FENCE_ITEM, "ack_received_at", "handoff_state",
            )}
            item_current = exists(select(GithubWorkItem.id).where(*(
                _same_value(getattr(GithubWorkItem, name), value) for name, value in initial_context.items()
            ), *(restored_ack or ())))
            scope_current = exists(select(TeamGithubScope.id).where(
                TeamGithubScope.id == scope.id,
                TeamGithubScope.enabled.is_(True),
                TeamGithubScope.merge_policy == "auto",
                TeamGithubScope.repo_owner == scope.repo_owner,
                TeamGithubScope.repo_name == scope.repo_name,
            ))
            initial_fence = select(and_(item_current, scope_current))
            try:
                initial_paths = await self._initial_merge_paths(db, item)
            except _InitialPlanUnverifiable as exc:
                await self._record_initial_path_hold(db, scope, item, client, pull, initial_context, exc.note)
                return
            if initial_paths is not None:
                initial_base = (pull.get("base") or {}).get("sha")
                path_note = await self._initial_path_hold(scope, client, initial_base, current_head, initial_paths)
                if path_note is not None:
                    await self._record_initial_path_hold(db, scope, item, client, pull, initial_context, path_note)
                    return
        # Owner readiness, labels and the base used for the comparison can change during GitHub reads.
        try:
            fresh_pull = await client.get_pull(scope.repo_owner, scope.repo_name, int(item.pr_number))
        except GithubRateLimited:
            raise
        except (httpx.HTTPError, GithubClientResponseError):
            await self._record_readiness_hold(
                db, item, "PR readiness could not be read; automatic merge is blocked.")
            return
        if initial_paths is not None and not await db.scalar(initial_fence):
            if restored_note_context is not None:
                await self._record_restored_proof_hold(db, scope, item, restored_note_context)
            return
        if not await self._validate_polled_pull_identity(
            db, scope, item, client, fresh_pull, retry_status=item.dispatch_status,
        ):
            return
        if self._classify_pull(fresh_pull) != "open":
            await self._process_review_item(db, scope, item, client, pull=fresh_pull, superseded_ok=superseded_ok)
            return
        if self._head_sha(fresh_pull) != current_head:
            item.dispatch_status = "verifying"
            await self._record_readiness_hold(
                db, item, "Head changed before auto-merge; verifying the current head.")
            return
        if initial_paths is not None and (fresh_pull.get("base") or {}).get("sha") != initial_base:
            await self._record_initial_path_hold(db, scope, item, client, fresh_pull, initial_context,
                InitialPathReason.MERGE_BASE_CHANGED.note)
            return
        readiness_note = self._draft_readiness_note(item, fresh_pull)
        if readiness_note is not None:
            await self._record_readiness_hold(db, item, readiness_note)
            return
        hold_note = await self._review_hold_note(scope, item, client, fresh_pull)
        if hold_note is not None:
            await self._record_readiness_hold(db, item, hold_note)
            return
        approval_fence = initial_fence if initial_paths is not None else None
        if await self._ordinary_final_checks_stop(
                db, scope, item, fresh_pull, acceptance_identity, current_head, settled_began,
                superseded_ok=superseded_ok, initial_fence=approval_fence):
            return
        # #1310: the attempt is durable before each path's final checks, which stay the last before the call.
        attempt_id = await merge_attempts.begin(
            db, scope_id=scope.id, item_id=item.id, pr_number=int(item.pr_number), head_sha=current_head,
            repository=f"{scope.repo_owner}/{scope.repo_name}")
        await db.commit()
        if fence is None:
            if await self._ordinary_final_checks_stop(
                    db, scope, item, fresh_pull, acceptance_identity, current_head, settled_began,
                    superseded_ok=superseded_ok, attempt_id=attempt_id, initial_fence=approval_fence):
                return
        if initial_fence is not None:
            try:
                current_paths = await self._initial_merge_paths(db, item)
            except _InitialPlanUnverifiable as exc:
                await self._record_initial_path_hold(db, scope, item, client, fresh_pull, initial_context, exc.note)
                await self._refuse_attempt(db, attempt_id, "initial_plan_unverifiable")
                return
            if current_paths != initial_paths:
                await self._record_initial_path_hold(db, scope, item, client, fresh_pull, initial_context,
                    InitialPathReason.INITIAL_PATHS_APPROVED_PATHS_CHANGED.note)
                await self._refuse_attempt(db, attempt_id, "initial_paths_changed")
                return
            if not await db.scalar(initial_fence):
                await self._refuse_attempt(db, attempt_id, "authority_changed")
                if restored_note_context is not None:
                    await self._record_restored_proof_hold(db, scope, item, restored_note_context)
                return
            from app.services.github_coordination_service import hold_code
            if hold_code():
                await self._refuse_attempt(db, attempt_id, "hold")
                return
        if restored_fence is not None:
            # A restored approval: its proof, the acceptance and the policy are one last read before the merge call.
            if not await db.scalar(restored_fence):
                await self._refuse_attempt(db, attempt_id, "authority_changed")
                await self._record_restored_proof_hold(db, scope, item, restored_note_context)
                return
            from app.services.github_coordination_service import hold_code
            if hold_code():
                await self._refuse_attempt(db, attempt_id, "hold")
                return
        if fence is not None:
            # The last await before the merge call is this one statement; the HOLD read and the call follow with none.
            if not await db.scalar(select(self._superseded_fence_holds(scope, item, fence))):
                await db.rollback()
                await db.refresh(scope)
                await self._refuse_attempt(db, attempt_id, "authority_changed")
                logger.info("Authority changed before the superseded-revision merge; nothing was merged")
                return
            from app.services.github_coordination_service import hold_code
            if hold_code():
                await db.rollback()
                await self._refuse_attempt(db, attempt_id, "hold")
                return
        try:
            merge = await client.merge_pull(
                scope.repo_owner,
                scope.repo_name,
                int(item.pr_number),
                expected_head_sha=current_head,
            )
        except GithubRateLimited as exc:
            await self._record_attempt_failure(db, attempt_id, exc)
            raise
        except httpx.HTTPStatusError as exc:
            await self._record_attempt_failure(db, attempt_id, exc)
            status_code = exc.response.status_code
            if status_code in _MERGE_TRANSIENT_STATUS_CODES or status_code >= 500:
                # Checks can start after the green read and before the merge.
                if not await self._wait_for_merge_checks(db, scope, item, client, current_head):
                    await self._record_transient_merge_failure(db, scope, item, str(exc))
            elif status_code == 403:
                await self._fallback_to_human_merge(
                    db,
                    item,
                    "Auto-merge blocked by repository policy; requires human merge.",
                )
            else:
                await self._fallback_to_human_merge(
                    db,
                    item,
                    f"Auto-merge failed with GitHub status {status_code}; requires human merge.",
                )
            return
        except GithubMergeUnconfirmed as exc:
            # A readable answer that confirms nothing is no delivery. The other items go on; the next poll reads the PR.
            await self._record_attempt_failure(db, attempt_id, exc)
            logger.warning("GitHub did not confirm the merge for work item %s; the next poll reads its PR", item.id)
            return
        except BaseException as exc:
            # Transport, malformed answers or a stop during the call: recorded, then handled as before.
            await self._record_attempt_failure(db, attempt_id, exc)
            raise

        # The merge response carries no merge time, so the sourced fact time
        # stays unknown (null); the record time is the observation time.
        await self._mark_merged_with_fact(
            db, item, {"number": item.pr_number},
            source="github_verification_service._process_review_item.auto_merge",
            confirmed_merge_sha=merge.get("sha"))
        item.auto_merged_at = datetime.utcnow()
        await merge_attempts.finish(db, attempt_id, merge_attempts.MERGED, None)
        await db.commit()
        await self._notify_blocker_merged(db, scope, item)

    async def _ordinary_final_checks_stop(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem, pull: dict, acceptance_identity,
        head: str, settled_began, *, superseded_ok: bool, attempt_id: int | None = None,
        initial_fence: Select[tuple[bool]] | None = None,
    ) -> bool:
        """Check final authority and refuse an existing attempt if the merge must stop."""
        restored_note_context = None
        if initial_fence is not None and item.ack_approval_round != item.approval_round_count:
            restored_note_context = {name: getattr(item, name) for name in (*_MERGE_FENCE_ITEM, "status_note")}
        note = await self._acceptance_note(db, scope, item, pull, acceptance_identity)
        if note is not None:
            await self._record_readiness_hold(db, item, note)
            if attempt_id is not None:
                await self._refuse_attempt(db, attempt_id, "acceptance_changed")
            return True
        reason = await self._approval_gate_reason(db, scope, item, acceptance_identity)
        if reason is not None:
            if initial_fence is not None and not await db.scalar(initial_fence):
                if attempt_id is not None:
                    await self._refuse_attempt(db, attempt_id, "authority_changed")
                if restored_note_context is not None:
                    await self._record_restored_proof_hold(db, scope, item, restored_note_context, reason)
                return True
            await self._fallback_to_human_merge(
                db, item, "Auto-merge blocked: distinct current-round leader approval is "
                f"required ({reason}).")
            if attempt_id is not None:
                await self._refuse_attempt(db, attempt_id, "approval_changed")
            return True
        withdrawn = await self._settled_context_note(db, scope, item, head, settled_began, superseded_ok=superseded_ok)
        if withdrawn is not None:
            await self._record_readiness_hold(db, item, withdrawn)
            if attempt_id is not None:
                await self._refuse_attempt(db, attempt_id, "settlement_changed")
            return True
        return False

    async def _refuse_attempt(self, db: AsyncSession, attempt_id: int, reason: str) -> None:
        """#1310: a fence stopped the recorded attempt before the call."""
        await merge_attempts.finish(db, attempt_id, merge_attempts.REFUSED, reason)
        await db.commit()

    async def _record_attempt_failure(self, db: AsyncSession, attempt_id: int, error: BaseException) -> None:
        """#1310: what a failed merge call proves, committed at once: an error that propagates may meet a rollback,
        and nothing else is pending since the attempt's own commit."""
        if isinstance(error, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
            return  # a stop during the call: the attempt stays unfinished, which reads as uncertain
        status, reason = merge_attempts.outcome(error)
        await merge_attempts.finish(db, attempt_id, status, reason)
        await db.commit()

    async def _capture_superseded_fence(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem, head: str | None = None,
    ) -> dict | str:
        """What the superseded-revision merge rests on, read before any awaited GitHub read, or why it cannot go ahead (#972).

        The item, the scope target, the preset's Leader slot, the exact revision row, the accepting review and the
        workspace lease are read as plain columns. The canonical Leader settlement keeps the lease and clears the
        escalation reason, so a missing lease or a set escalation reason is not that path and is refused precisely.
        """
        item_row = (await db.execute(
            select(*(getattr(GithubWorkItem, name) for name in _MERGE_FENCE_ITEM),
                   GithubWorkItem.handoff_state, GithubWorkItem.escalation_reason,
                   GithubWorkItem.delivery_policy, GithubWorkItem.delivery_policy_revision)
            .where(GithubWorkItem.id == item.id)
        )).mappings().first()
        if item_row is None:
            return "Auto-merge blocked: the work item could not be read."
        if item_row["handoff_state"] is not None or item_row["escalation_reason"] is not None:
            return "Auto-merge blocked: the item is in a handoff or an escalation, which this path does not cover."
        scope_row = (await db.execute(
            select(*(getattr(TeamGithubScope, name) for name in _MERGE_FENCE_SCOPE))
            .where(TeamGithubScope.id == scope.id))).mappings().first()
        revision = (await db.execute(
            select(GithubAttemptScopeRevision.__table__)
            .where(GithubAttemptScopeRevision.work_item_id == item.id,
                   GithubAttemptScopeRevision.dispatch_nonce == item_row["dispatch_nonce"],
                   GithubAttemptScopeRevision.revision == item_row["active_scope_revision"],
                   GithubAttemptScopeRevision.status == "superseded",
                   GithubAttemptScopeRevision.phase == "implementation")
        )).mappings().first()
        if scope_row is None or revision is None:
            return "Auto-merge blocked: the superseded revision or the scope could not be read."
        lease = (await db.execute(
            select(GithubWorkspace.id, GithubWorkspace.lease_token, GithubWorkspace.leased_at)
            .where(GithubWorkspace.id == revision["expected_workspace_id"], GithubWorkspace.leased_item_id == item.id,
                   GithubWorkspace.scope_id == scope.id, GithubWorkspace.enabled.is_(True))
        )).mappings().first()
        if lease is None or not lease["lease_token"]:
            return ("Auto-merge blocked: the item's workspace lease is missing, released or replaced; "
                    "a superseded revision is promoted only while its owner still holds the lease.")
        if not (isinstance(revision["expected_lease_token_hash"], str)
                and github_approval_service.lease_token_matches(lease["lease_token"],
                                                                revision["expected_lease_token_hash"])):
            return ("Auto-merge blocked: the workspace was acquired again and its lease is not the one this revision "
                    "was approved with; a superseded revision is promoted only while its owner holds that lease.")
        leader_slot_id = await db.scalar(select(AgentTeamPreset.leader_slot_id)
                                         .where(AgentTeamPreset.id == scope_row["preset_id"]))
        review = (await db.execute(
            select(GithubHeadReview.id, GithubHeadReview.reviewer_member_id).where(
                GithubHeadReview.work_item_id == item.id, GithubHeadReview.dispatch_nonce == item_row["dispatch_nonce"],
                GithubHeadReview.pr_number == item_row["pr_number"], GithubHeadReview.status == "active",
                GithubHeadReview.head_sha == (head or item_row["last_verified_sha"]),
                GithubHeadReview.verdict == "accepted",
            ).order_by(GithubHeadReview.id.desc()).limit(1))).mappings().first()
        if review is None:
            return "Auto-merge blocked: no active acceptance of the verified head could be read."
        return {"item": dict(item_row), "scope": dict(scope_row), "revision": dict(revision), "lease": dict(lease),
                "leader_slot_id": leader_slot_id, "review": dict(review)}

    @staticmethod
    def _review_holds(scope: TeamGithubScope, review, owner_slot_id, leader_slot_id, *conditions):
        """The acceptance fits, and its author still occupies an enabled slot apart from the owner and the Leader."""
        return exists(
            select(review.id)
            .join(MailTeamMember, MailTeamMember.id == review.reviewer_member_id)
            .join(AgentTeamSlot, AgentTeamSlot.id == MailTeamMember.team_slot_id)
            .where(*conditions, AgentTeamSlot.enabled.is_(True),
                   MailTeamMember.team_preset_id == scope.preset_id, AgentTeamSlot.preset_id == scope.preset_id,
                   AgentTeamSlot.id != owner_slot_id, AgentTeamSlot.id != leader_slot_id,
                   # the accepting member is still the current occupant of its slot
                   MailTeamMember.id == _latest_member(MailTeamMember.team_slot_id)))

    async def _restored_merge_fence(self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem, head: str, proof):
        """The one statement that a merge on a restored approval rests on, or ``None`` without an acceptance (#3649).

        ``proof`` binds the item, owner, Leader, lease and approvals. This adds the auto policy and the acceptance of
        the exact head: the latest active review, or the consumed review of the item's completed revision.
        """
        team = (await db.execute(select(TeamGithubScope.verifier_roles, AgentTeamPreset.leader_slot_id).join(
            AgentTeamPreset, AgentTeamPreset.id == TeamGithubScope.preset_id).where(TeamGithubScope.id == scope.id))).one()
        on_head = (GithubHeadReview.work_item_id == item.id, GithubHeadReview.dispatch_nonce == item.dispatch_nonce,
                   GithubHeadReview.pr_number == item.pr_number, GithubHeadReview.head_sha == head,
                   GithubHeadReview.status == "active")
        table, row = GithubHeadReview, GithubAttemptScopeRevision
        accepted = await db.scalar(select(table.id).where(*on_head).order_by(table.id.desc()).limit(1))
        latest, conditions = accepted or 0, on_head
        if accepted is None:
            # The same bindings as in the acceptance gate: the review, its completed revision and its check watch.
            table, watch = GithubRevisionReview, GithubRequiredCheckWatch
            conditions = (table.work_item_id == item.id, table.head_sha == head, table.status == "consumed",
                table.dispatch_nonce == item.dispatch_nonce,
                table.settled_by_member_id.is_not(None), exists(select(row.id).where(
                    row.id == table.revision_id, row.work_item_id == item.id, row.dispatch_nonce == item.dispatch_nonce,
                    row.revision == item.active_scope_revision, row.status == "completed", row.completed_at.is_not(None),
                    row.owner_slot_id == item.owner_slot_id, row.phase == "implementation",
                    row.submitted_head_sha == head, row.expected_lease_token_hash == table.expected_lease_token_hash)),
                exists(select(watch.id).where(
                    watch.id == table.watch_id, watch.work_item_id == item.id, watch.dispatch_nonce == item.dispatch_nonce,
                    watch.scope_revision == item.active_scope_revision, watch.pr_number == item.pr_number,
                    watch.owner_slot_id == item.owner_slot_id, watch.head_sha == head)))
            accepted = await db.scalar(select(table.id).where(*conditions).order_by(table.id.desc()).limit(1))
        if accepted is None:
            return None
        return select(GithubWorkItem.id).where(
            *proof,
            exists(select(TeamGithubScope.id).where(TeamGithubScope.id == scope.id, TeamGithubScope.merge_policy == "auto",
                _same_value(TeamGithubScope.verifier_roles, team.verifier_roles))),
            ~exists(select(GithubHeadReview.id).where(*on_head, GithubHeadReview.id > latest)),
            self._review_holds(scope, table, item.owner_slot_id, team.leader_slot_id, table.id == accepted, *conditions,
                table.verdict == "accepted", reviewer_role_matches(
                    ("verifier",) if team.verifier_roles is None else team.verifier_roles)))

    @staticmethod
    def _superseded_fence_holds(scope: TeamGithubScope, item: GithubWorkItem, fence: dict):
        """One statement that is true only while everything captured is unchanged and no pause or approval is open.

        A single SQL statement is coherent where several awaited reads are not, so a change cannot fall between its
        parts. It adds what the captured values do not say: the auto policy and autonomy on, the Leader slot still
        enabled, the accepting reviewer still the current verifier, and no waiting or paused observation or pending
        approval request.
        """
        began = fence["item"]
        item_ok = exists(select(GithubWorkItem.id).where(
            *(_same_value(getattr(GithubWorkItem, name), began[name]) for name in _MERGE_FENCE_ITEM),
            GithubWorkItem.handoff_state.is_(None), GithubWorkItem.escalation_reason.is_(None),
            *policy_context_conditions((began["delivery_policy_revision"], began["delivery_policy"])),
        ))
        scope_ok = exists(select(TeamGithubScope.id).join(
            AgentTeamPreset, AgentTeamPreset.id == TeamGithubScope.preset_id).where(
            *(_same_value(getattr(TeamGithubScope, name), fence["scope"][name]) for name in _MERGE_FENCE_SCOPE),
            TeamGithubScope.enabled.is_(True), TeamGithubScope.merge_policy == "auto",
            AgentTeamPreset.autonomy_enabled.is_(True),
            _same_value(AgentTeamPreset.leader_slot_id, fence["leader_slot_id"]),
        ))
        leader_ok = exists(select(AgentTeamSlot.id).where(
            AgentTeamSlot.id == fence["leader_slot_id"], AgentTeamSlot.enabled.is_(True)))
        revision_ok = exists(select(GithubAttemptScopeRevision.id).where(
            GithubAttemptScopeRevision.status == "superseded",
            *(_same_value(column, fence["revision"][column.name]) for column in GithubAttemptScopeRevision.__table__.columns)))
        lease = fence["lease"]
        lease_ok = exists(select(GithubWorkspace.id).where(
            GithubWorkspace.id == lease["id"], GithubWorkspace.leased_item_id == item.id,
            GithubWorkspace.scope_id == scope.id, GithubWorkspace.enabled.is_(True),
            GithubWorkspace.lease_token == lease["lease_token"], _same_value(GithubWorkspace.leased_at, lease["leased_at"])))
        review_ok = GithubVerificationService._review_holds(
            scope, GithubHeadReview, began["owner_slot_id"], fence["leader_slot_id"],
            GithubHeadReview.id == fence["review"]["id"], GithubHeadReview.status == "active",
            GithubHeadReview.verdict == "accepted", func.lower(func.trim(AgentTeamSlot.role)) == "verifier")
        # the approver is the current Leader-slot member, the owner slot is enabled with a current member, and the
        # two are distinct people
        occupants_ok = exists(select(GithubWorkItem.id).where(
            GithubWorkItem.id == item.id,
            GithubWorkItem.ack_approver_member_id == _latest_member(fence["leader_slot_id"]),
            _latest_member(GithubWorkItem.owner_slot_id).is_not(None),
            GithubWorkItem.ack_approver_member_id != _latest_member(GithubWorkItem.owner_slot_id),
            exists(select(AgentTeamSlot.id).where(
                AgentTeamSlot.id == GithubWorkItem.owner_slot_id, AgentTeamSlot.enabled.is_(True),
                AgentTeamSlot.preset_id == scope.preset_id)),
        ))
        quiet = ~exists(select(GithubOwnerObservationPause.id).where(
            GithubOwnerObservationPause.work_item_id == item.id,
            GithubOwnerObservationPause.status.in_(("waiting", "paused"))))
        no_pending = ~exists(select(GithubApprovalRequest.id).where(
            GithubApprovalRequest.work_item_id == item.id, GithubApprovalRequest.status == "pending"))
        return and_(item_ok, scope_ok, leader_ok, revision_ok, lease_ok, review_ok, occupants_ok, quiet, no_pending)

    @staticmethod
    async def _record_fenced_note(db: AsyncSession, item: GithubWorkItem, began: dict, note: str) -> None:
        """Write a refusal note only while the attempt it was read for is still the one on the item (#972).

        The note is decided after awaited reads; a new dispatch that replaced the item meanwhile keeps its own note.
        """
        claim = await db.execute(update(GithubWorkItem).where(
            *(_same_value(getattr(GithubWorkItem, name), value) for name, value in began.items()),
        ).values(status_note=note, updated_at=datetime.utcnow()).execution_options(synchronize_session=False))
        if claim.rowcount != 1:
            await db.rollback()
            return
        await db.commit()
        await db.refresh(item)

    async def _record_restored_proof_hold(self, db, scope, item, began, reason=None) -> None:
        """Explain a refused restored-approval check; this read never grants merge authority."""
        if reason is None:
            reason = await github_approval_service.restored_ack_failure(db, item, scope)
        await self._record_fenced_note(db, item, began,
            f"Restored approval blocks merge: {reason or 'the restored approval, acceptance or merge policy changed'}.")

    async def _record_initial_path_hold(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem, client: GithubClient,
        pull: dict, began: dict, note: str,
    ) -> None:
        reason = initial_path_reason(note)
        if reason is None:
            await self._record_fenced_note(db, item, began, note)
            return

        now = datetime.utcnow()
        head = began["last_verified_sha"]
        attempt = sha256(f"{began['dispatch_nonce']}:{began['pr_number']}:{head}".encode()).hexdigest()
        original_readiness = item.initial_paths_readiness
        readiness = original_readiness if isinstance(original_readiness, dict) else {}
        observation = {"attempt": attempt, "base": (pull.get("base") or {}).get("sha"), "reason_code": reason.code}
        previous = readiness.get("merge_hold")
        since = now
        if (item.status_note == note and isinstance(previous, dict)
                and all(previous.get(field) == value for field, value in observation.items())):
            try:
                previous_since = datetime.fromisoformat(previous["since"])
                if previous_since.tzinfo is None and previous_since <= now:
                    since = previous_since
            except (KeyError, TypeError, ValueError):
                pass
        observed_readiness = {**readiness, "merge_hold": {**observation, "since": since.isoformat()}}
        identity = tuple(_same_value(getattr(GithubWorkItem, key), value) for key, value in began.items())
        # Issue polling can change updated_at. Keep the observation with the path evidence instead.
        recorded = await db.execute(update(GithubWorkItem).where(
            *identity, _same_value(GithubWorkItem.initial_paths_readiness, original_readiness),
            _same_value(GithubWorkItem.status_note, item.status_note),
        ).values(status_note=note, updated_at=now if since == now else GithubWorkItem.updated_at,
                 initial_paths_readiness=observed_readiness).execution_options(synchronize_session=False))
        if recorded.rowcount != 1:
            await db.rollback()
            return
        await db.commit()
        await db.refresh(item)
        if now - since <= timedelta(seconds=settings.github_dispatch_interval_seconds):
            return
        if any(getattr(item, name) != value for name, value in began.items()):
            return

        key = f"initial-path-hold:{item.id}:{attempt}"
        if await db.scalar(select(MailMessage.id).where(MailMessage.delivery_key == key)) is not None:
            return
        policy_guard = policy_context(item)
        if not await self._initial_path_notice_is_current(db, scope, item, client, pull, began, head):
            return

        from app.services.github_coordination_service import hold_code

        scope_current = exists(select(TeamGithubScope.id).where(
            TeamGithubScope.id == began["scope_id"], TeamGithubScope.enabled.is_(True),
            TeamGithubScope.merge_policy == "auto", TeamGithubScope.repo_owner == scope.repo_owner,
            TeamGithubScope.repo_name == scope.repo_name,
            _same_value(TeamGithubScope.delivery_policy_revision, scope.delivery_policy_revision),
            _same_value(TeamGithubScope.delivery_policy, scope.delivery_policy),
        ))
        # Claim only a still-current hold before making the notice durable in the same transaction.
        claim = await db.execute(update(GithubWorkItem).where(
            *identity, *policy_context_conditions(policy_guard), GithubWorkItem.status_note == note,
            same_value(GithubWorkItem.initial_paths_readiness, observed_readiness), scope_current,
        ).values(updated_at=GithubWorkItem.updated_at).execution_options(synchronize_session=False))
        if claim.rowcount != 1 or hold_code():
            await db.rollback()
            await db.refresh(item)
            return
        try:
            async with db.begin_nested():
                _, leader = await agent_mail_service._dispatch_participants(db, item)
                if leader is not None and await db.scalar(
                    select(MailMessage.id).where(MailMessage.delivery_key == key)
                ) is None:
                    await agent_mail_service.send_message(db, MailMessageCreate(
                        kind="message", recipient_member_id=leader.id,
                        subject=f"Auto-merge path check blocked for issue #{item.issue_number}",
                        body_markdown=(f"PR #{item.pr_number} at `{head}` remains blocked. {reason.summary}\n\n"
                                       f"First observed at {since.isoformat(timespec='seconds')}Z. "
                                       "If the block persists, send the evidence to the Supervisor."),
                        payload={"kind": "initial_path_hold", "work_item_id": item.id,
                                 "pr_number": item.pr_number, "head_sha": head, "reason_code": reason.code},
                    ), delivery_key=key, commit=False, auto_nudge=False)
        except Exception as exc:
            await recover_session(db, exc)
            # A Mail failure must not discard the persisted gate reason or affect merge decisions.
            logger.warning("Could not send first-plan path notice for work item %s", began["id"])
        await db.commit()

    async def _initial_path_notice_is_current(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem, client: GithubClient,
        pull: dict, began: dict, head: str,
    ) -> bool:
        try:
            fresh = await client.get_pull(scope.repo_owner, scope.repo_name, began["pr_number"])
            base = pull.get("base") or {}
            self._verify_pull_identity(fresh, scope, item, expected_base=base["ref"])
            if (self._classify_pull(fresh) != "open" or fresh.get("number") != began["pr_number"]
                    or self._head_sha(fresh) != head or fresh["base"].get("sha") != base.get("sha")
                    or fresh.get("mergeable_state") == "blocked"
                    or self._draft_readiness_note(item, fresh) is not None):
                return False
            acceptance_identity = (began["pr_number"], began["dispatch_nonce"], began["scope_id"])
            return (await self._review_hold_note(scope, item, client, fresh) is None
                    and await self._acceptance_note(db, scope, item, fresh, acceptance_identity) is None
                    and await self._head_is_green(scope, client, head, item=item))
        except GithubRateLimited:
            raise
        except (ValueError, GithubClientResponseError, GithubCheckObservationError, httpx.HTTPError):
            return False

    @staticmethod
    def _draft_readiness_note(item: GithubWorkItem, pull: dict) -> str | None:
        if type(pull.get("draft")) is not bool:
            return "PR draft state could not be read; automatic merge is blocked."
        if pull["draft"]:
            if GithubVerificationService._classify_pull(pull) is None:
                return "PR state could not be read; automatic merge is blocked."
            return _draft_note(item.pr_number)
        return None

    @staticmethod
    async def _record_readiness_hold(db: AsyncSession, item: GithubWorkItem, note: str) -> None:
        item.status_note = note
        item.updated_at = datetime.utcnow()
        await db.commit()

    async def _acceptance_note(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem, pull: dict, identity=None,
    ) -> str | None:
        """Auto-merge needs the team's verifier to have accepted this exact head; it fails closed."""
        from app.services import github_head_acceptance_service as acceptance
        head = self._head_sha(pull)
        if not head:
            # An unreadable head is demoted to re-verification by the head check that follows; it cannot merge.
            return None
        return await acceptance.gate_note(db, scope, item, head, identity)

    async def _review_hold_note(
        self, scope: TeamGithubScope, item: GithubWorkItem, client: GithubClient, pull: dict,
    ) -> str | None:
        label = scope.review_hold_label
        if label is None:
            return None
        unknown = "Review hold labels could not be read; automatic merge is blocked."
        if not isinstance(label, str) or not label.strip():
            return "Review hold label is invalid; automatic merge is blocked."
        try:
            issue = await client.get_issue(scope.repo_owner, scope.repo_name, item.issue_number)
        except GithubRateLimited:
            raise
        except (httpx.HTTPError, GithubClientResponseError):
            return unknown
        if not isinstance(issue, dict) or type(issue.get("number")) is not int or issue["number"] != item.issue_number:
            return unknown
        for record in (pull, issue):
            labels = record.get("labels")
            if not isinstance(labels, list) or any(
                not isinstance(entry, dict) or not isinstance(entry.get("name"), str)
                for entry in labels
            ):
                return unknown
        if any(entry["name"] == label for record in (pull, issue) for entry in record["labels"]):
            return f"PR #{item.pr_number} is held for independent review. Hold label: {label}."
        return None

    @staticmethod
    async def _clear_stale_ci_signal(db, scope, item, head_sha):
        """Discard an old head's check failure without treating the current checks as successful."""
        if not required_ci_attention.stale_for_head(item, head_sha):
            return True
        watched_head = item.verification_head_sha
        if not await claim_policy_context(db, item, policy_context(item)):
            await db.refresh(scope)
            return False
        await db.refresh(item, ["checks_unavailable_since", "checks_unavailable_reason",
                                "checks_unavailable_head_sha", "verification_head_sha"])
        still_current = item.verification_head_sha in (watched_head, head_sha)
        if still_current and required_ci_attention.stale_for_head(item, head_sha):
            required_ci_attention.note_readable(item)
        await db.commit()
        return still_current

    @staticmethod
    async def _claim_polled_context(db, item, revision=None, policy_guard=None, also=("verification_head_sha",)):
        """Take the writer after a GitHub answer. The item and its revision must still be what this poll has read.

        Else the answer is late: this raises, and nothing is written over the newer decision (#3266).
        """
        current = await claim_policy_context(db, item, policy_guard or policy_context(item))
        if current:
            await lock_terminal_transition(db, item, *also)
        if current and revision is not None:
            read = GithubAttemptScopeRevision
            current = await db.scalar(select(read.id).where(
                read.id == revision.id, read.status == revision.status,
                _same_value(read.submitted_head_sha, revision.submitted_head_sha),
                _same_value(read.submitted_at, revision.submitted_at))) is not None
        if not current:
            raise TerminalRevisionContextChanged("terminal_revision_context_changed")

    async def _claim_for_error_note(self, db, scope, item, revision, *also) -> bool:
        """Say if an unreadable answer may still leave its note on the item."""
        try:
            await self._claim_polled_context(db, item, revision, also=also)
        except TerminalRevisionContextChanged:
            await db.rollback()
            await db.refresh(scope)
            return False
        return True

    async def _validate_polled_pull_identity(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        client: GithubClient,
        pull: dict,
        *,
        retry_status: str,
        revision: GithubAttemptScopeRevision | None = None,
        fence: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        try:
            if item.dispatch_base_ref is None:
                raise ValueError("prepared dispatch base is missing")
            expected_base = await self.normalize_base_ref(
                scope,
                client,
                token=None,
                base_ref=item.dispatch_base_ref,
            )
            self._verify_pull_identity(
                pull,
                scope,
                item,
                expected_base=expected_base,
            )
        except ValueError as exc:
            await (fence() if fence else self._claim_polled_context(db, item, revision))
            note = f"PR #{item.pr_number} identity verification failed: {exc}"
            await self._record_product_verification_failure(
                db,
                scope,
                item,
                self._head_sha(pull) if revision is not None else None,
                note,
                subject="GitHub pull request identity verification failed",
                body_markdown=note,
                payload={
                    "kind": "github_dispatch_pr_identity_invalid",
                    "work_item_id": item.id,
                    "pr_number": item.pr_number,
                },
                retry_status=retry_status,
                revision=revision,
            )
            return False
        return True

    async def _approval_gate_reason(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        identity=None,
    ) -> str | None:
        """Why the Leader approval does not authorize this merge, or ``None`` when it does.

        The approval and owner columns and the preset's Leader slot are read fresh with column-level queries, so a
        change committed by another connection while GitHub was awaited is seen at the merge boundary. ``identity``
        is the (PR number, dispatch nonce, scope id) the operation started with.
        """
        fresh = (await db.execute(select(
            GithubWorkItem.ack_enforcement_epoch, GithubWorkItem.ack_approval_round,
            GithubWorkItem.approval_round_count, GithubWorkItem.ack_approver_member_id,
            GithubWorkItem.owner_slot_id, GithubWorkItem.pr_number, GithubWorkItem.dispatch_nonce,
            GithubWorkItem.scope_id).where(GithubWorkItem.id == item.id))).one_or_none()
        if fresh is None:
            return "the work item could not be read"
        if identity is not None and (fresh.pr_number, fresh.dispatch_nonce, fresh.scope_id) != tuple(identity):
            await db.refresh(item)
            return "the pull request or attempt changed during verification"
        if fresh.ack_enforcement_epoch != 1:
            return "approval was not recorded under enforced identity"
        if fresh.ack_approval_round != fresh.approval_round_count:
            reason = await github_approval_service.restored_ack_failure(db, item, scope)
            if reason is not None:
                return f"approval is missing or belongs to a stale round ({reason})"
            if (item.pr_number, item.dispatch_nonce, item.scope_id, item.approval_round_count) != (
                    fresh.pr_number, fresh.dispatch_nonce, fresh.scope_id, fresh.approval_round_count):
                return "the pull request or attempt changed during verification"
        leader_slot_id = (await db.execute(select(AgentTeamPreset.leader_slot_id)
            .where(AgentTeamPreset.id == scope.preset_id))).scalar_one_or_none()
        leader_slot = (
            await db.execute(
                select(AgentTeamSlot)
                .where(
                    AgentTeamSlot.preset_id == scope.preset_id,
                    AgentTeamSlot.id == leader_slot_id,
                    AgentTeamSlot.enabled.is_(True),
                )
            )
        ).scalar_one_or_none()
        if leader_slot is None:
            return "no enabled leader slot exists"
        leader_member = await github_dispatch_service._slot_member(db, leader_slot.id)
        if leader_member is None or fresh.ack_approver_member_id != leader_member.id:
            return "approver is not the current designated leader"
        owner_member = (await github_dispatch_service._slot_member(db, fresh.owner_slot_id)
                        if fresh.owner_slot_id is not None else None)
        if owner_member is None:
            return "current owner is not registered"
        if owner_member.id == fresh.ack_approver_member_id:
            return "owner and approver are not distinct"
        return None

    async def _wait_for_merge_checks(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        client: GithubClient,
        head_sha: str,
    ) -> bool:
        """Wait for head checks without charging implementation retries."""
        ci_context = await github_ci_watch_service.capture(db, scope, item)
        policy = effective_policy(item, scope)
        checks = await observe_tracked_checks(db, scope, item, client, head_sha, policy)
        if ci_context is not None and policy.required_checks and not await self._completion_head_is_current(
                db, scope, item, client, head_sha):
            return True
        previous_note = item.status_note
        observed = await github_ci_watch_service.observe(
            db, scope, item, head_sha, checks, policy, context=ci_context)
        if observed is None:
            await self._record_deferred_ci_observation(db, ci_context, previous_note)
            return True
        status = await client.get_combined_status_for_ref(
            scope.repo_owner, scope.repo_name, head_sha,
        )
        required_ci_attention.note_readable(item)
        pending = self._pending_merge_checks(check_runs_for_policy(policy, checks, head_sha), status, head_sha)
        if not pending:
            # A later pending period on this head starts its own wait (#1037).
            item.merge_wait_head_sha = None
            item.merge_wait_started_at = None
            return False
        now = datetime.utcnow()
        if item.merge_wait_head_sha != head_sha or item.merge_wait_started_at is None:
            item.merge_wait_head_sha = head_sha
            item.merge_wait_started_at = now
        names = ", ".join(pending)
        wait_minutes = scope.merge_check_wait_minutes
        if now - item.merge_wait_started_at >= timedelta(minutes=wait_minutes):
            await self._fallback_to_human_merge(
                db,
                item,
                f"Auto-merge blocked: GitHub checks stalled for {wait_minutes} minutes on head {head_sha}. "
                f"Pending checks: {names}.",
            )
        else:
            item.status_note = f"Auto-merge waiting for checks on head {head_sha}: {names}."
            item.updated_at = now
        await db.commit()
        return True

    @staticmethod
    def _pending_merge_checks(checks: list[dict], status: dict, head_sha: str) -> list[str]:
        """The names of the head's check runs and commit statuses that have not finished."""
        pending = [
            str(check.get("name") or check.get("id") or "unnamed check")
            for check in checks
            if check.get("head_sha") in (None, head_sha)
            and (check.get("status") != "completed" or check.get("conclusion") is None)
        ]
        contexts = status.get("statuses") or []
        pending_contexts = [
            str(context.get("context") or "unnamed commit status")
            for context in contexts
            if context.get("state") == "pending"
        ]
        pending.extend(pending_contexts)
        # Combined success covers every context, including paged-out contexts.
        # Failure can hide pending contexts. Incomplete evidence cannot charge
        # a retry. An empty aggregate pending response means no status exists.
        total_contexts = status.get("total_count", len(contexts))
        if status.get("state") == "pending" and total_contexts and not pending_contexts:
            pending.append("pending commit status contexts")
        elif total_contexts > len(contexts) and status.get("state") != "success":
            pending.append("unobserved commit status contexts")
        return pending

    async def _cleared_fallback_note(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem, client: GithubClient, pull: dict,
    ) -> str | None:
        """The note for a human-merge fallback whose cause has cleared, or ``None`` while it stays with a human (#1037).

        Only two causes clear by themselves: the daily cap, once usage is below it, and a check stall, once the
        policy's checks and commit statuses on the same verified head have finished green. Every other fallback
        needs a person. A cleared item goes back through every gate of the automatic merge path.
        """
        note = item.status_note or ""
        if note.startswith(_CAP_FALLBACK_PREFIX):
            used, cap = await self._auto_merge_usage(db, scope)
            if used < cap:
                return f"Auto-merge offered again: {used} of {cap} automatic merges in the last 24 hours."
            return None
        if note.startswith(_STALL_FALLBACK_PREFIX):
            head = self._head_sha(pull)
            if not head or head != item.merge_wait_head_sha:
                return None
            policy = effective_policy(item, scope)
            checks = await observe_tracked_checks(db, scope, item, client, head, policy)
            status = await client.get_combined_status_for_ref(scope.repo_owner, scope.repo_name, head)
            required_ci_attention.note_readable(item)
            if self._pending_merge_checks(check_runs_for_policy(policy, checks, head), status, head):
                return None
            # A finished red status is neither pending nor a check run; any status present must have succeeded.
            if (status.get("total_count") or status.get("statuses")) and status.get("state") != "success":
                return None
            if not await self._head_is_green(scope, client, head, item=item):
                return None
            return f"Auto-merge offered again: the checks on head {head} finished."
        return None

    async def _record_transient_merge_failure(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        note: str,
    ) -> None:
        item.retry_count += 1
        # C12: implementation retry evidence, in the charge's transaction.
        from app.services import factory_audit_service as _audit
        await _audit.record_retry_charge(
            db, item_id=item.id, scope_id=item.scope_id, revision_id=None,
            retry_class="implementation", counter_value=item.retry_count,
            reason_code="transient_merge_failure",
            source="github_verification_service._record_transient_merge_failure")
        if item.retry_count > scope.max_verification_retries:
            await self._fallback_to_human_merge(
                db,
                item,
                f"Auto-merge retry budget exhausted after transient merge failure: {note}",
            )
        else:
            self._set_failure_note(
                item, f"Transient merge failure; will retry: {note}"
            )
            item.updated_at = datetime.utcnow()
        await db.commit()

    async def _process_combined_status(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        client: GithubClient,
        pull: dict,
        *,
        revision: GithubAttemptScopeRevision | None = None,
        policy_guard: tuple | None = None,
    ) -> bool:
        policy_guard = policy_guard if policy_guard is not None else policy_context(item)
        head_sha = self._head_sha(pull)
        await db.commit()  # No write stays open while GitHub answers (#3266).
        status = await client.get_combined_status_for_ref(
            scope.repo_owner,
            scope.repo_name,
            head_sha or "",
        )
        await self._claim_polled_context(db, item, revision, policy_guard)
        required_ci_attention.note_readable(item)
        contexts = status.get("statuses") or []
        if not contexts:
            return False
        state = status.get("state")
        if state in _STATUS_SUCCESS_STATES:
            await self._promote_verified_item(
                db,
                scope,
                item,
                client,
                pull,
                head_sha,
                revision=revision,
                policy_guard=policy_guard,
            )
            return True
        if state in _STATUS_FAILURE_STATES:
            note = f"GitHub commit status failed: {state}"
            await self._record_product_verification_failure(
                db,
                scope,
                item,
                head_sha,
                note,
                subject="GitHub commit status failed",
                body_markdown=(
                    f"GitHub commit status failed for issue #{item.issue_number} / "
                    f"PR #{item.pr_number}.\n\n{note}"
                ),
                payload={
                    "kind": "github_dispatch_status_failed",
                    "work_item_id": item.id,
                    "pr_number": item.pr_number,
                },
                retry_status="dispatched",
                revision=revision,
            )
            return True
        item.status_note = "GitHub commit statuses are still pending."
        item.updated_at = datetime.utcnow()
        await db.commit()
        return True

    async def _handle_no_check_signal(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        head_sha: str | None,
        *,
        revision: GithubAttemptScopeRevision | None = None,
    ) -> None:
        grace_started_at = (
            revision.submitted_at
            if revision is not None and revision.submitted_at is not None
            else item.verification_started_at or item.updated_at or item.created_at
        )
        grace_age = datetime.utcnow() - grace_started_at
        if grace_age < timedelta(seconds=settings.github_check_signal_grace_seconds):
            item.status_note = "Waiting for GitHub check-runs or commit statuses to appear."
            item.updated_at = datetime.utcnow()
            await db.commit()
            return
        if revision is not None:
            await self._record_product_verification_failure(
                db,
                scope,
                item,
                head_sha,
                "No GitHub check-runs or commit statuses found for PR.",
                subject="GitHub verification found no check signal",
                body_markdown=(
                    f"No GitHub check-runs or commit statuses appeared for issue "
                    f"#{item.issue_number} / PR #{item.pr_number}."
                ),
                payload={
                    "kind": "github_dispatch_no_check_signal",
                    "work_item_id": item.id,
                    "pr_number": item.pr_number,
                },
                retry_status="dispatched",
                revision=revision,
            )
            return
        await github_dispatch_service.escalate(
            db,
            item,
            "retry_count_exhausted",
            "No GitHub check-runs or commit statuses found for PR.",
        )
        await db.commit()

    async def _promote_verified_item(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        client: GithubClient,
        pull: dict,
        head_sha: str | None,
        *,
        revision: GithubAttemptScopeRevision | None = None,
        policy_guard: tuple | None = None,
        advisory: str = "",
    ) -> None:
        policy_guard = policy_guard if policy_guard is not None else policy_context(item)
        if not await claim_policy_context(db, item, policy_guard):
            return
        readiness_note = self._draft_readiness_note(item, pull)
        if readiness_note is not None:
            item.last_verified_sha = head_sha
            await self._record_readiness_hold(db, item, readiness_note + advisory)
            return
        await db.commit()  # No write stays open while GitHub answers (#3266).
        pull = await client.get_pull(scope.repo_owner, scope.repo_name, int(item.pr_number))
        if not await self._validate_polled_pull_identity(  # It can ask GitHub for the default branch.
            db, scope, item, client, pull, retry_status=item.dispatch_status, revision=revision,
        ):
            return
        # No network call from here to the commit. A decision made while GitHub answered wins.
        await self._claim_polled_context(db, item, revision, policy_guard)
        if revision is not None and not await self._submitted_head_is_current(
            db, item, revision, self._head_sha(pull),
        ):
            return
        if self._head_sha(pull) != head_sha:
            await self._record_readiness_hold(
                db, item, "Head changed before readiness; verifying the current head.")
            return
        readiness_note = self._draft_readiness_note(item, pull)
        if readiness_note is not None:
            item.last_verified_sha = head_sha
            await self._record_readiness_hold(db, item, readiness_note + advisory)
            return
        if revision is not None:
            if not await self._submitted_head_is_current(
                db,
                item,
                revision,
                self._head_sha(pull),
            ):
                return
            revision.status = "completed"
            revision.completed_at = datetime.utcnow()
            await self._record_revision_outcome(
                db, item, revision, "completed",
                source="github_verification_service._promote_verified_item")
        item.last_verified_sha = head_sha
        item.dispatch_status = "ready_for_review"
        item.status_note = f"PR #{item.pr_number} is ready for review." + advisory
        item.updated_at = datetime.utcnow()
        if scope.merge_policy == "human":
            await self._notify_code_pr_ready_for_review(db, item)
        await db.commit()
        await self._process_review_item(db, scope, item, client, pull=pull)

    async def _submitted_head_is_current(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        revision: GithubAttemptScopeRevision,
        current_head_sha: str | None,
    ) -> bool:
        if (
            revision.status == "submitted"
            and revision.submitted_head_sha is not None
            and hmac.compare_digest(revision.submitted_head_sha, current_head_sha or "")
        ):
            return True

        now = datetime.utcnow()
        revision.status = "active"
        revision.submitted_head_sha = None
        revision.submitted_at = None
        item.dispatch_status = "dispatched"
        item.continuation_activated_at = now
        item.continuation_nudged_at = None
        item.status_note = (
            "The PR head changed after continuation completion; submit the current "
            "head again so Albiex Synth City can revalidate the approved paths."
        )
        item.updated_at = now
        await github_dispatch_service.notify_owner(
            db,
            item,
            subject="Continuation head changed before verification",
            body_markdown=(
                f"PR #{item.pr_number} changed after scope revision "
                f"{revision.revision} was submitted. Re-run the approved checks and "
                "report continuation_completed for the current head; Albiex Synth City will "
                "revalidate the exact approved paths before verification resumes."
            ),
            payload={
                "kind": "github_continuation_head_changed",
                "work_item_id": item.id,
                "pr_number": item.pr_number,
                "scope_revision": revision.revision,
                "current_head_sha": current_head_sha,
            },
        )
        await db.commit()
        return False

    async def _auto_merge_usage(
        self, db: AsyncSession, scope: TeamGithubScope
    ) -> tuple[int, int]:
        """Automatic merges in the last 24 hours and the scope's daily cap."""
        return await self.auto_merges_last_24h(db, scope.id), scope.max_auto_merges_per_day

    @staticmethod
    async def auto_merges_last_24h(db: AsyncSession, scope_id: int) -> int:
        since = datetime.utcnow() - timedelta(days=1)
        return int(await db.scalar(
            select(func.count(GithubWorkItem.id)).where(
                GithubWorkItem.scope_id == scope_id,
                GithubWorkItem.auto_merged_at.is_not(None),
                GithubWorkItem.auto_merged_at >= since,
            )
        ) or 0)

    async def _auto_merge_budget_exhausted(
        self, db: AsyncSession, scope: TeamGithubScope
    ) -> bool:
        used, cap = await self._auto_merge_usage(db, scope)
        return used >= cap

    @staticmethod
    def _not_fired(code: str, detail: str, head_sha: str | None) -> dict:
        """Why an accepted, ready, unheld PR was not merged automatically (a stable code and the facts)."""
        return {"code": code, "detail": detail, "head_sha": head_sha}

    async def _add_operator_not_fired(
        self, db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem, not_fired: dict,
    ) -> None:
        """Add (never commit) the Supervisor's notice: a system row that only the bound Supervisor's inbox shows.

        It is built like the "Leader approval waiting" notice: no member receipts, and a payload shape that
        ``agent_team_supervisor_service`` recognizes. The caller commits it together with the item's note and the
        Leader's notice, so a failure anywhere leaves none of them and the next poll retries the whole set.
        """
        from app.services.operations_health_service import record_uncovered_notice

        preset = await db.get(AgentTeamPreset, scope.preset_id)
        if preset is None:
            return
        if preset.supervisor_actor_id is None:
            await record_uncovered_notice(db, preset.id, "auto_merge_not_fired")
            return
        key = (
            f"auto-merge-not-fired:{item.id}:{item.pr_number}:{not_fired['head_sha']}:"
            f"{not_fired['code']}:{not_fired['detail']}:operator"
        )
        if await db.scalar(select(MailMessage.id).where(MailMessage.delivery_key == key)) is not None:
            return
        db.add(MailMessage(
            kind="message",
            sender_type="system",
            audience_type="team_preset",
            audience_id=str(preset.id),
            subject="Auto-merge did not fire",
            body_markdown=(
                f"PR #{item.pr_number} for issue #{item.issue_number} is accepted but was not merged "
                f"automatically: {not_fired['code']} ({not_fired['detail']}). "
                "It needs a manual merge under the configured policy. This notice grants no merge authority."
            ),
            payload={
                "notice": "auto_merge_not_fired", "work_item_id": item.id, "pr_number": item.pr_number,
                "reason": not_fired["code"], "detail": not_fired["detail"], "head_sha": not_fired["head_sha"],
                "supervisor_actor_id": preset.supervisor_actor_id,
            },
            delivery_key=key,
        ))

    def _mark_merged(self, item: GithubWorkItem) -> None:
        item.dispatch_status = "merged"
        item.escalation_reason = None
        item.status_note = None
        item.updated_at = datetime.utcnow()

    async def _mark_merged_with_fact(
        self, db: AsyncSession, item: GithubWorkItem, pull: dict | None, *, source: str,
        confirmed_merge_sha: str | None = None,
    ) -> None:
        # R02: the sourced merge outcome is recorded in the merge transaction,
        # bound to the attempt, revision and PR artifact.
        from app.services import factory_audit_service as _audit
        from app.services.github_issue_closure_service import queue_issue_closure

        await lock_terminal_transition(db, item)
        await _audit.record_merged_delivery(db, item, pull, source=source, confirmed_merge_sha=confirmed_merge_sha)
        self._mark_merged(item)
        await complete_current_revision(db, item, source=source, terminal_status="merged")
        await queue_issue_closure(db, item)

    async def _record_revision_outcome(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        revision: GithubAttemptScopeRevision,
        status: str,
        *,
        source: str,
    ) -> None:
        # R08: the preserved revision result, in the result's transaction.
        from app.services import factory_audit_service as _audit
        await _audit.record_revision_outcome(
            db, item_id=item.id, revision_id=revision.id, status=status, source=source)

    async def _fallback_to_human_merge(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        note: str,
        *,
        not_fired: dict | None = None,
        scope: TeamGithubScope | None = None,
    ) -> None:
        item.dispatch_status = "ready_for_review"
        item.escalation_reason = None
        item.status_note = note
        item.updated_at = datetime.utcnow()
        try:
            if not_fired is not None and scope is not None:
                await self._add_operator_not_fired(db, scope, item, not_fired)
            # The Leader's notice commits last: the note, the operator notice and this notice persist together.
            await self._notify_code_pr_ready_for_review(
                db, item, fallback_note=note, not_fired=not_fired)
            await db.commit()
        except BaseException:
            await db.rollback()
            raise

    async def _notify_code_pr_ready_for_review(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        *,
        fallback_note: str | None = None,
        not_fired: dict | None = None,
    ) -> None:
        body = (
            f"Code PR #{item.pr_number} is ready for human review for "
            f"issue #{item.issue_number}: {item.issue_title}\n\n"
            f"Verified head: {item.last_verified_sha or 'unknown'}. "
            "CI readiness does not establish independent review acceptance.\n\n"
            + github_dispatch_service.review_rework_guidance(item)
            + "\n\n" + HUMAN_REVIEW_SUMMARY_GUIDANCE
        )
        payload = {
            "kind": "github_dispatch_code_pr_ready",
            "work_item_id": item.id,
            "pr_number": item.pr_number,
            "verified_head_sha": item.last_verified_sha,
        }
        if fallback_note:
            body = f"{body}\n\nAuto-merge fell back to human merge: {fallback_note}"
            payload["auto_merge_fallback"] = True
            payload["fallback_note"] = fallback_note
            if not_fired is not None:
                payload["auto_merge_not_fired"] = not_fired
        completion_id = await github_ci_watch_service.completion_id(db, item)
        if completion_id is not None and fallback_note is None:
            # The durable completion already notified the Leader and reviewer.
            # Keep the owner's ready-state notice without another team-wide wake.
            await github_dispatch_service.notify_owner(db, item, subject="Code PR ready for review",
                body_markdown=body, payload=payload, delivery_key=f"required-checks:{completion_id}:owner-ready")
            return
        await github_dispatch_service.notify_team(
            db,
            item=item,
            subject="Code PR ready for review",
            body_markdown=body,
            payload=payload,
        )

    def _failed_check_note(self, checks: list[dict]) -> str:
        names = ", ".join(str(check.get("name") or check.get("id")) for check in checks)
        return f"GitHub check failed: {names}"

    @staticmethod
    def _set_failure_note(item: GithubWorkItem, note: str) -> str:
        if item.status_note and item.status_note.startswith(_HUMAN_MERGE_NOTE_PREFIXES):
            return item.status_note
        item.status_note = note
        return note

    async def _escalate_implementation_exhaustion(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        revision: GithubAttemptScopeRevision,
        note: str,
        *,
        attempt_exhausted: bool,
    ) -> None:
        revision.status = "exhausted"
        if attempt_exhausted:
            await github_dispatch_service.escalate(
                db,
                item,
                "continuation_budget_exhausted",
                note,
            )
            return
        await github_dispatch_service.escalate(
            db,
            item,
            "continuation_revision_exhausted",
            note,
        )

    async def _record_product_verification_failure(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        head_sha: str | None,
        note: str,
        *,
        subject: str,
        body_markdown: str,
        payload: dict,
        retry_status: str,
        revision: GithubAttemptScopeRevision | None,
        owner_notice_sent: bool = False,
    ) -> None:
        if revision is None:
            await self._record_failed_verification_attempt(
                db,
                scope,
                item,
                head_sha,
                note,
                owner_notice_sent=owner_notice_sent,
                subject=subject,
                body_markdown=body_markdown,
                payload=payload,
                retry_status=retry_status,
            )
            return

        await lock_terminal_transition(db, item)  # The decision of another writer wins, before anything is charged.
        await db.refresh(item)
        await db.refresh(revision)
        if (
            item.active_scope_revision != revision.revision
            or item.dispatch_nonce != revision.dispatch_nonce
            or item.attempt_phase != "implementation"
            or revision.phase != "implementation"
            or revision.status not in {"active", "submitted"}
        ):
            raise ContinuationCompletionError("stale_continuation_context")

        same_head = (
            revision.failed_head_count > 0
            and revision.last_failed_head_sha == head_sha
        )
        revision_count, total_failed_heads = (
            await github_approval_service.continuation_budget_usage(
                db,
                item.id,
                item.dispatch_nonce,
            )
        )
        if same_head:
            revision_exhausted = (
                revision.failed_head_count >= revision.max_failed_heads
            )
            attempt_exhausted = (
                total_failed_heads >= scope.max_continuation_failed_heads
                or (
                    revision_exhausted
                    and revision_count >= scope.max_continuation_revisions
                )
            )
            if revision_exhausted or attempt_exhausted:
                await self._escalate_implementation_exhaustion(
                    db,
                    item,
                    revision,
                    note,
                    attempt_exhausted=attempt_exhausted,
                )
            elif item.dispatch_status != retry_status or revision.status != "active":
                now = datetime.utcnow()
                item.dispatch_status = retry_status
                item.continuation_activated_at = now
                item.continuation_nudged_at = None
                item.updated_at = now
                revision.status = "active"
                revision.submitted_head_sha = None
                revision.submitted_at = None
                self._set_failure_note(item, note)
            await db.commit()
            if not owner_notice_sent:
                await self._notify_continuation_verification_failure(
                    db,
                    item,
                    revision,
                    head_sha,
                    subject=subject,
                    body_markdown=body_markdown,
                    payload=payload,
                )
            return
        revision.failed_head_count += 1
        revision.last_failed_head_sha = head_sha
        item.retry_count += 1
        # C12: implementation retry evidence, in the charge's transaction.
        from app.services import factory_audit_service as _audit
        await _audit.record_retry_charge(
            db, item_id=item.id, scope_id=item.scope_id, revision_id=revision.id,
            retry_class="implementation", counter_value=item.retry_count,
            reason_code="product_verification_failure",
            source="github_verification_service._record_product_verification_failure")
        item.last_verified_sha = head_sha
        self._set_failure_note(item, note)
        revision_exhausted = revision.failed_head_count >= revision.max_failed_heads
        attempt_exhausted = (
            total_failed_heads + 1 >= scope.max_continuation_failed_heads
            or (
                revision_exhausted
                and revision_count >= scope.max_continuation_revisions
            )
        )
        if revision_exhausted or attempt_exhausted:
            await self._escalate_implementation_exhaustion(
                db,
                item,
                revision,
                note,
                attempt_exhausted=attempt_exhausted,
            )
        else:
            now = datetime.utcnow()
            revision.status = "active"
            revision.submitted_head_sha = None
            revision.submitted_at = None
            item.dispatch_status = retry_status
            item.continuation_activated_at = now
            item.continuation_nudged_at = None
            item.updated_at = now
        await db.commit()
        if not owner_notice_sent:
            await self._notify_continuation_verification_failure(
                db,
                item,
                revision,
                head_sha,
                subject=subject,
                body_markdown=body_markdown,
                payload=payload,
            )

    async def _notify_continuation_verification_failure(
        self,
        db: AsyncSession,
        item: GithubWorkItem,
        revision: GithubAttemptScopeRevision,
        head_sha: str | None,
        *,
        subject: str,
        body_markdown: str,
        payload: dict,
    ) -> None:
        evidence = {
            **payload,
            "retry_count": item.retry_count,
            "head_sha": head_sha,
            "scope_revision": revision.revision,
            "revision_failed_head_count": revision.failed_head_count,
        }
        # A rerun on the same head can fail a different check without charging a new head.
        content = json.dumps([subject, body_markdown, evidence], sort_keys=True, separators=(",", ":"))
        digest = sha256(content.encode("utf-8")).hexdigest()
        await github_dispatch_service.notify_owner(
            db,
            item,
            subject=subject,
            body_markdown=body_markdown,
            payload=evidence,
            delivery_key=(
                f"github-continuation:{revision.id}:verification-failure:{head_sha or 'no-head'}:{digest}"
            ),
        )

    async def _record_failed_verification_attempt(
        self,
        db: AsyncSession,
        scope: TeamGithubScope,
        item: GithubWorkItem,
        head_sha: str | None,
        note: str,
        *,
        subject: str,
        body_markdown: str,
        payload: dict,
        retry_status: str,
        owner_notice_sent: bool = False,
    ) -> None:
        # Hold the item from here to the commit. The charge, the owner's Mail and the new state are saved together.
        await lock_terminal_transition(db, item)
        if head_sha and item.last_verified_sha == head_sha:
            if item.dispatch_status != retry_status:
                item.dispatch_status = retry_status
                self._set_failure_note(item, note)
                item.updated_at = datetime.utcnow()
            await db.commit()
            return

        item.last_verified_sha = head_sha
        item.retry_count += 1
        # C12: implementation retry evidence, in the charge's transaction.
        from app.services import factory_audit_service as _audit
        await _audit.record_retry_charge(
            db, item_id=item.id, scope_id=item.scope_id, revision_id=None,
            retry_class="implementation", counter_value=item.retry_count,
            reason_code="failed_verification_attempt",
            source="github_verification_service._record_failed_verification_attempt")
        self._set_failure_note(item, note)
        wake = None
        if not owner_notice_sent:
            wake = await github_dispatch_service.notify_owner(
                db,
                item,
                subject=subject,
                body_markdown=body_markdown,
                payload={
                    **payload,
                    "retry_count": item.retry_count,
                    "head_sha": head_sha,
                },
                commit=False,
            )
        if item.retry_count > scope.max_verification_retries:
            await github_dispatch_service.escalate(
                db,
                item,
                "retry_count_exhausted",
                note,
            )
        else:
            item.dispatch_status = retry_status
            item.updated_at = datetime.utcnow()
        await db.commit()
        if wake is not None:
            await agent_mail_service.auto_nudge_members(db, {wake[0]}, message_ids=[wake[1]])

    def _head_sha(self, pull: dict) -> str | None:
        sha = (pull.get("head") or {}).get("sha")
        return str(sha) if sha else None

    async def _head_is_green(
        self, scope: TeamGithubScope, client: GithubClient, head_sha: str | None,
        *, item: GithubWorkItem | None = None
    ) -> bool:
        if not head_sha:
            return False
        try:
            checks = await client.list_check_runs_for_ref(scope.repo_owner, scope.repo_name, head_sha)
        except GithubCheckObservationError as exc:
            exc.head_sha = head_sha
            raise
        policy = effective_policy(item, scope) if item is not None else scope_policy(scope)
        if not checks or required_check_blockers(policy, checks, head_sha):
            return False
        checks = check_runs_for_policy(policy, checks, head_sha)
        if any(
            check.get("status") != "completed" or check.get("conclusion") is None
            for check in checks
        ):
            return False
        if not all(check.get("conclusion") in _SUCCESS_CONCLUSIONS for check in checks):
            return False
        # #1076: this one status read decides. A failed, errored, pending or unobserved commit status is not green,
        # even when an earlier read saw success; an empty aggregate (no statuses at all) is.
        status = await client.get_combined_status_for_ref(scope.repo_owner, scope.repo_name, head_sha)
        return not (self._failed_status_contexts(status) or self._pending_merge_checks([], status, head_sha))

    async def _failed_commit_statuses(self, scope: TeamGithubScope, client: GithubClient, head_sha: str) -> list[str]:
        """Read the head's commit statuses and name the contexts that ended in failure or error, for a note (#1076)."""
        return self._failed_status_contexts(
            await client.get_combined_status_for_ref(scope.repo_owner, scope.repo_name, head_sha))

    @staticmethod
    def _failed_status_contexts(status: dict) -> list[str]:
        """The contexts in failure or error (#1076); a failed aggregate with no listed context fails closed."""
        contexts = status.get("statuses") or []
        failed = [
            str(context.get("context") or "unnamed commit status")
            for context in contexts
            if isinstance(context, dict) and context.get("state") in _STATUS_FAILURE_STATES
        ]
        if not failed and status.get("state") in _STATUS_FAILURE_STATES:
            failed.append("failed commit status contexts")  # the aggregate failed, but its contexts were not listed
        return failed


github_verification_service = GithubVerificationService()
