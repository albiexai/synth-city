"""Deliver an accepted head through the recovery merge policy."""

import asyncio
from collections.abc import Awaitable, Callable
import logging
import re

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import GithubWorkItem, TeamGithubScope
from app.services.github_accepted_delivery_service import DeliveryPolicy, _merge_flow
from app.services.github_client import GithubClient
from app.services.operations_health_service import operations_health_service

logger = logging.getLogger(__name__)


async def recovery_merge(
    db: AsyncSession, item: GithubWorkItem, scope: TeamGithubScope, client: GithubClient, *,
    head: str, reason: str, actor: dict, policy: DeliveryPolicy,
    authority_check: Callable[[AsyncSession], Awaitable[None]],
) -> dict:
    """Verify the returned commit as evidence of the confirmed merge."""
    item_id = item.id
    owner, repo = scope.repo_owner, scope.repo_name
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 45
    merge_budget = asyncio.timeout_at(deadline)

    async def observe_parents(result: dict) -> dict:
        # GitHub has confirmed the irreversible action. Its request budget must
        # not cancel local settlement, and parent evidence gets its own bound.
        merge_budget.reschedule(None)
        sha = result.get("sha")
        merge_sha = sha if isinstance(sha, str) and re.fullmatch(r"[a-f0-9]{40}", sha) else None
        parent_check = "unavailable"
        remaining = min(5.0, deadline - loop.time())
        if merge_sha is not None and remaining > 0:
            try:
                async with asyncio.timeout(remaining):
                    parents = await client.get_commit_parents(owner, repo, merge_sha)
                    parent_check = "ok" if len(parents) >= 2 and parents[1] == head else "mismatch"
            except Exception:
                # Evidence retrieval cannot invalidate GitHub's confirmed merge.
                pass
        return {"merge_commit_sha": merge_sha, "parent_check": parent_check}

    async with merge_budget:
        merged = await _merge_flow(
            db, item, scope, client, head=head, actor=actor, policy=policy,
            audit_kind="recovery_merge", authority_check=authority_check, reason=reason,
            post_merge_evidence=observe_parents,
        )
    if merged["parent_check"] != "ok":
        try:
            async with asyncio.timeout(5):
                await operations_health_service.reconcile_recovery_merge_findings(db, item_id=item_id)
        except Exception:
            # The merge, cap charge and audit are already committed. The
            # operations poll can recreate the finding from that audit.
            await db.rollback()
            logger.warning("Recovery merge finding publication deferred for work item %s", item_id)
    return merged
