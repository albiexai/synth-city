"""Deliver an accepted head through the recovery merge policy."""

import asyncio
from collections.abc import Awaitable, Callable
import re

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import GithubWorkItem, TeamGithubScope
from app.services.github_accepted_delivery_service import DeliveryPolicy, _merge_flow
from app.services.github_client import GithubClient
from app.services.operations_health_service import operations_health_service


async def recovery_merge(
    db: AsyncSession, item: GithubWorkItem, scope: TeamGithubScope, client: GithubClient, *,
    head: str, reason: str, actor: dict, policy: DeliveryPolicy,
    authority_check: Callable[[AsyncSession], Awaitable[None]],
) -> dict:
    """Verify the returned commit as evidence of the confirmed merge."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 45

    async def record_parent_evidence(result: dict) -> dict:
        sha = result.get("sha")
        merge_sha = sha if isinstance(sha, str) and re.fullmatch(r"[a-f0-9]{40}", sha) else None
        parent_check = "unavailable"
        # Leave time in the request budget to persist the confirmed merge and audit.
        remaining = min(5.0, deadline - loop.time() - 1.0)
        if merge_sha is not None and remaining > 0:
            try:
                async with asyncio.timeout(remaining):
                    parents = await client.get_commit_parents(scope.repo_owner, scope.repo_name, merge_sha)
                    parent_check = "ok" if len(parents) >= 2 and parents[1] == head else "mismatch"
            except Exception:
                # Evidence retrieval cannot invalidate GitHub's confirmed merge.
                pass
        if parent_check != "ok":
            await operations_health_service.record_recovery_merge_parent_mismatch(
                db, scope_id=scope.id, item_id=item.id, merge_sha=merge_sha,
                expected_head=head, parent_check=parent_check,
            )
        return {"merge_commit_sha": merge_sha, "parent_check": parent_check}

    async with asyncio.timeout_at(deadline):
        return await _merge_flow(
            db, item, scope, client, head=head, actor=actor, policy=policy,
            audit_kind="recovery_merge", authority_check=authority_check, reason=reason,
            post_merge_evidence=record_parent_evidence,
        )
