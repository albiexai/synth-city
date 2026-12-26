"""Give back the reservation of an item that has not started (DP-D7c, #2696).

The item, its workspace lease and its push credential change together, or not at all. The item update runs inside the
transaction of the lease release, after that release has read the owner: without an owner no credential is revoked.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, exists, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import GithubWorkItem, GithubWorkspace, TeamGithubScope
from app.services.github_dispatch_service import (
    _ATTEMPT_MARKERS, _START_IDENTITY_FIELDS, _item_identity, _item_identity_clause,
)
from app.services.github_workspace_service import (
    GithubWorkspaceConfigError, GithubWorkspaceCredentialRevokeError, _redact_git_diagnostic, github_workspace_service,
)
from app.services.session_recovery import recover_session

_CLEARED = dict.fromkeys(
    (*_ATTEMPT_MARKERS, "owner_slot_id", "routing_method", "dispatched_at", "workspace_wait_reason"))


@dataclass(frozen=True)
class Reservation:
    """What the caller read. Only exactly this is given back."""

    item_id: int
    identity: tuple
    owner_slot_id: int | None
    mark_event_id: int | None
    acquisition: tuple | None  # workspace id, leased_at, lease_token
    own_claim: bool = False  # the caller itself made this `dispatched` claim: the row does not show who did


class _Refused(Exception):
    """The item or its lease is not the one that the caller read."""


def reservation_of(item: GithubWorkItem, workspace: GithubWorkspace | None) -> Reservation:
    return Reservation(
        item_id=item.id, identity=_item_identity(item), owner_slot_id=item.owner_slot_id,
        mark_event_id=(item.attention_disposition or {}).get("audit_event_id"),
        acquisition=workspace and (workspace.id, workspace.leased_at, workspace.lease_token),
    )


async def release_unstarted(
    db: AsyncSession, scope: TeamGithubScope, reservation: Reservation, *,
    then: Mapping[str, Any], audit: Callable[[], Awaitable[Any]] | None = None,
    only_if: Sequence[ColumnElement[bool]] = (), if_kept: Mapping[str, Any] | None = None,
) -> bool:
    """Write ``then``, free the builder and release the exact lease in one transaction. False: nothing was given back.

    When the credential cannot be revoked or the configuration cannot be restored, the item keeps its owner, attempt
    and lease and waits as `workspace_not_released`. dispatch_pending then retries the release before any launch.
    ``only_if``: more conditions on the item, for each of these writes. ``if_kept``: the hold and the mark to write in that case.
    """
    status = dict(zip(_START_IDENTITY_FIELDS, reservation.identity))["dispatch_status"]
    if status != "pending" and not (status == "dispatched" and reservation.own_claim):
        return False
    item_id, scope_id = reservation.item_id, scope.id
    mark = GithubWorkItem.attention_disposition["audit_event_id"].as_integer()
    unchanged = (
        GithubWorkItem.id == item_id, _item_identity_clause(reservation.identity),
        GithubWorkItem.scope_id == scope_id, GithubWorkItem.first_brief_at.is_(None),
        mark.is_not_distinct_from(reservation.mark_event_id), *only_if,
    )
    applied = False

    async def settle() -> None:
        nonlocal applied
        if applied:
            return  # the lease release calls this fence up to three times
        result = await db.execute(update(GithubWorkItem).where(
            *unchanged, ~exists().where(GithubWorkspace.leased_item_id == item_id),
        ).values(**then, **_CLEARED, approval_round_count=0, updated_at=datetime.utcnow())
            .execution_options(synchronize_session="fetch"))
        if result.rowcount != 1:
            raise _Refused
        if audit is not None:
            await audit()
        applied = True

    try:
        if reservation.acquisition is None:
            await db.commit()  # close a WAL read snapshot before the conditional write
            await settle()
            await db.commit()
            return True
        workspace_id, leased_at, lease_token = reservation.acquisition
        if not await github_workspace_service.force_release_acquisition(
            db, actor_kind="scheduler", actor_scheduler="github_dispatch_scheduler", workspace_id=workspace_id,
            scope_id=scope_id, item_id=item_id, expected_leased_at=leased_at, lease_token=lease_token,
            before_commit=settle,
        ):
            raise _Refused
        return True
    except (GithubWorkspaceConfigError, GithubWorkspaceCredentialRevokeError) as error:
        await recover_session(db, error, discard=True)
        kept = if_kept or {}
        await db.execute(update(GithubWorkItem).where(*unchanged).values(
            dispatch_status="pending", pending_reason="workspace_not_released",
            status_note=_redact_git_diagnostic(str(error)), updated_at=datetime.utcnow(),
            dependency_hold=kept.get("dependency_hold", GithubWorkItem.dependency_hold),
            dependency_checked_at=kept.get("dependency_checked_at", GithubWorkItem.dependency_checked_at),
            attention_disposition=kept.get("attention_disposition", GithubWorkItem.attention_disposition),
        ).execution_options(synchronize_session="fetch"))
        await db.commit()
        return False
    except _Refused as refusal:
        await recover_session(db, refusal, discard=True)
        return False
    except BaseException:
        await db.rollback()
        raise
