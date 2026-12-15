"""Test helper: every decision-style wait that has started and not ended (#1666).

Moved out of ``app/services/decision_wait_service.py``: production code never called it, and only these tests read
the open waits it lists.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import FactoryAuditEvent, FactoryContextKey
from app.services.decision_wait_service import (
    CEILING_ENDED, CEILING_STARTED, EFFORT_ENDED, EFFORT_STARTED, ENDED, HOLD_ENDED, HOLD_STARTED, INPUT_ENDED,
    INPUT_STARTED, MAIL_ENDED, MAIL_STARTED, PAUSE_ENDED, PAUSE_STARTED, STARTED, wait_operation,
)


@dataclass(frozen=True)
class DecisionWait:
    request_id: int
    request_kind: str | None
    owner_member_id: int | None
    awaited_member_id: int | None
    started_at: datetime
    age_seconds: float | None
    state: str  # "open", or "unknown" when the work item was deleted before the request ended
    reason: str | None = None
    # "decision", "mail", "effort" or "ceiling" (keyed by message id), "input" (keyed by pane binding id), "hold"
    # (keyed by request id) or "pause" (keyed by pause id)
    wait_kind: str = "decision"
    awaited_actor_id: int | None = None


async def unended_decision_waits(
    db: AsyncSession, *, now: datetime, team_context_key: str | None = None,
) -> list[DecisionWait]:
    """Every started wait without an end: open with its age, or unknown when its work item was deleted."""
    query = select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == STARTED)
    if team_context_key is not None:
        query = query.where(FactoryAuditEvent.team_context_key == team_context_key)
    starts = (await db.scalars(query.order_by(FactoryAuditEvent.id))).all()
    ended = set((await db.execute(select(FactoryAuditEvent.operation_id, FactoryAuditEvent.item_context_key).where(
        FactoryAuditEvent.event_kind == ENDED))).all())
    retired = set((await db.scalars(select(FactoryContextKey.context_key).where(
        FactoryContextKey.key_kind == "item", FactoryContextKey.retired_at.is_not(None)))).all())
    waits = []
    for start in starts:
        values = start.after_values or {}
        request_id = values.get("wait_request_id")
        if not isinstance(request_id, int) or (wait_operation(ENDED, request_id), start.item_context_key) in ended:
            continue
        began, deleted = start.fact_time or start.occurred_at, start.item_context_key in retired
        waits.append(DecisionWait(
            request_id=request_id, request_kind=values.get("request_kind"),
            owner_member_id=values.get("owner_member_id"), awaited_member_id=values.get("awaited_member_id"),
            started_at=began, age_seconds=None if deleted else (now - began).total_seconds(),
            state="unknown" if deleted else "open", reason="work item deleted" if deleted else None))
    for kind, (start_kind, end_kind) in {"mail": (MAIL_STARTED, MAIL_ENDED), "input": (INPUT_STARTED, INPUT_ENDED),
                                         "effort": (EFFORT_STARTED, EFFORT_ENDED),
                                         "ceiling": (CEILING_STARTED, CEILING_ENDED),
                                         "hold": (HOLD_STARTED, HOLD_ENDED),
                                         "pause": (PAUSE_STARTED, PAUSE_ENDED)}.items():
        query = select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == start_kind)
        if team_context_key is not None:
            query = query.where(FactoryAuditEvent.team_context_key == team_context_key)
        ended_ids = set((await db.execute(select(FactoryAuditEvent.operation_id, FactoryAuditEvent.item_context_key)
                                          .where(FactoryAuditEvent.event_kind == end_kind))).all())
        for start in (await db.scalars(query.order_by(FactoryAuditEvent.id))).all():
            # An end matches its start's item lifetime too (effort waits; Mail and input waits carry none).
            if (start.operation_id.replace(start_kind, end_kind, 1), start.item_context_key) in ended_ids:
                continue
            values, began = start.after_values or {}, start.fact_time or start.occurred_at
            # An item-bound wait (effort, ceiling, hold, pause) whose work item was deleted is unknown, as for
            # decision waits.
            deleted = start.item_context_key is not None and start.item_context_key in retired
            waits.append(DecisionWait(
                request_id=(values.get("wait_message_id") or values.get("wait_binding_id")
                            or values.get("wait_request_id") or values.get("wait_pause_id")),
                request_kind=values.get("request_kind"), owner_member_id=values.get("owner_member_id"),
                awaited_member_id=values.get("awaited_member_id"), started_at=began,
                age_seconds=None if deleted else (now - began).total_seconds(),
                state="unknown" if deleted else "open", reason="work item deleted" if deleted else None,
                wait_kind=kind, awaited_actor_id=values.get("awaited_actor_id")))
    return waits
