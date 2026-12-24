"""Which work items a builder may already have received, from before v4.7 recorded it (DP-D7b, #2695).

v4.7 writes ``first_brief_at`` together with the assignment Mail. Older rows have no such moment, so each start of the
factory looks for evidence. When in doubt, the item counts as started: it is never withdrawn or sent again by itself.

Known limit: v4.7 prepares an attempt, the factory is downgraded, and v4.6.1 goes on with that attempt. Its Mail fails,
and it stops before it records the launch. No row shows that, and the item counts as not started. That is right for the
brief, which nobody received. A session without a brief can stay open.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import Row, String, cast, func, inspect, null, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import AgentTeamLaunchItem, FactoryAuditEvent, GithubWorkItem, GithubWorkspace, MailMessage

NOTE = ("The factory cannot tell whether a builder received this work. "
        "Check the builder, then retry or end the item.")

# All of them exist in v4.6.1: the check before an upgrade reads the old database.
_COLUMNS = (
    "id", "scope_id", "created_at", "updated_at", "dispatch_status", "escalation_reason", "active_scope_revision",
    "launch_id", "dispatch_nonce", "dispatch_attempt", "dispatched_at", "brief_message_id", "ack_received_at",
    "pr_number",
)


@dataclass(frozen=True)
class StartEvidence:
    """What other tables say about one item. A moment is the first one."""

    launches: tuple[tuple[str, str], ...] = ()  # action and status of each entry of its last launch
    launched_at: datetime | None = None
    mail_at: datetime | None = None  # an assignment or a handoff
    owner_contact_at: datetime | None = None
    pull_request_at: datetime | None = None


def classify_start(row: Any, evidence: StartEvidence) -> Literal["started", "not_started", "uncertain"]:
    """Judge one item. ``row`` has the columns above and, in a v4.7 database, ``unstarted_attempt``."""
    failed_spawn = any(action == "spawn" and status.startswith(("failed", "blocked"))
                       for action, status in evidence.launches)
    spawned = any(action == "spawn" for action, _ in evidence.launches) and not failed_spawn
    if spawned or any(fact is not None for fact in (
        evidence.mail_at, row.brief_message_id, row.ack_received_at, row.pr_number, evidence.pull_request_at,
        evidence.owner_contact_at,
    )):
        return "started"
    if failed_spawn or row.escalation_reason == "launch_outcome_unknown":
        # Before the rule for v4.7: v4.7 launches only after a stored Mail, so v4.6.1 did this after a downgrade.
        return "uncertain"
    if row.unstarted_attempt is not None and row.unstarted_attempt == row.dispatch_attempt:
        return "not_started"
    if row.dispatch_attempt == 0 and row.launch_id is None and row.dispatch_nonce is None:
        return "not_started"
    # A retry keeps the launch. So the entry speaks for the whole item only when there was one attempt, with a result.
    waits_for_launch = row.dispatch_status == "pending" and row.dispatch_nonce is not None
    if row.dispatch_attempt == 1 and not waits_for_launch and evidence.launches and all(
        action in ("reuse", "adopt", "blocked", "skip") for action, _ in evidence.launches
    ):
        return "not_started"
    return "uncertain"


async def read_start_evidence(db: AsyncSession) -> list[tuple[Row, StartEvidence]]:
    """Every item without a recorded start, with its evidence. It only reads, also from a v4.6.1 database."""
    connection = await db.connection()
    present = await connection.run_sync(
        lambda sync: {column["name"] for column in inspect(sync).get_columns("github_work_items")})
    item = GithubWorkItem
    open_start = item.first_brief_at.is_(None) if "first_brief_at" in present else item.id.is_not(None)
    unstarted = item.unstarted_attempt if "unstarted_attempt" in present else null().label("unstarted_attempt")
    rows = (await db.execute(select(
        *(getattr(item, name) for name in _COLUMNS), unstarted).where(open_start).order_by(item.id))).all()

    launches: dict[int, list[Row]] = {}
    for entry in await db.execute(select(
        item.id, AgentTeamLaunchItem.action, AgentTeamLaunchItem.status, AgentTeamLaunchItem.created_at,
    ).join(AgentTeamLaunchItem, AgentTeamLaunchItem.launch_id == item.launch_id).where(open_start)):
        launches.setdefault(entry.id, []).append(entry)

    async def first(moment, source, *conditions) -> dict[int, datetime]:
        return dict((await db.execute(select(item.id, func.min(moment)).join(source, conditions[0])
                                      .where(open_start, *conditions[1:]).group_by(item.id))).tuples().all())

    # A payload is free text from its sender. So only the factory's own Mail counts; its old rows have no sender type.
    # The ids are compared as text: PostgreSQL would stop at a stored value that is no integer.
    # SQLite can give the id of a deleted item to a new one. The Mail of the deleted item is older.
    mails = await first(
        MailMessage.created_at, MailMessage,
        MailMessage.indexed_payload_key("work_item_id").as_string() == cast(item.id, String),
        MailMessage.indexed_payload_key("kind").as_string().in_(
            ("github_dispatch_assignment", "github_dispatch_handoff")),
        MailMessage.sender_member_id.is_(None), MailMessage.sender_actor_id.is_(None),
        or_(MailMessage.sender_type == "system", MailMessage.sender_type.is_(None)),
        MailMessage.created_at >= item.created_at)
    contacts = await first(
        GithubWorkspace.lease_last_owner_contact_at, GithubWorkspace, GithubWorkspace.leased_item_id == item.id,
        GithubWorkspace.lease_last_owner_contact_at.is_not(None))
    pulls = await first(
        FactoryAuditEvent.occurred_at, FactoryAuditEvent, FactoryAuditEvent.item_id == item.id,
        FactoryAuditEvent.event_kind == "delivery_evidence",
        FactoryAuditEvent.context_snapshot["artifact"].as_string().like("%/pull/%"))
    return [(row, StartEvidence(
        launches=tuple((entry.action, entry.status) for entry in launches.get(row.id, ())),
        launched_at=min((entry.created_at for entry in launches.get(row.id, ())), default=None),
        mail_at=mails.get(row.id), owner_contact_at=contacts.get(row.id), pull_request_at=pulls.get(row.id),
    )) for row in rows]


async def record_existing_starts(db: AsyncSession) -> None:
    """At every start of the factory, in the caller's transaction. A repeat changes nothing.

    It writes no Mail and wakes nobody, because a command line runs it too. The attention views show the item.
    """
    from app.services import factory_audit_service as audit

    for row, evidence in await read_start_evidence(db):
        answer = classify_start(row, evidence)
        if answer == "not_started":
            continue
        moment = min((known for known in (
            evidence.mail_at, evidence.launched_at, evidence.owner_contact_at, evidence.pull_request_at,
            row.dispatched_at, row.ack_received_at,
        ) if known is not None), default=row.updated_at)
        unchanged = update(GithubWorkItem).where(
            GithubWorkItem.id == row.id, GithubWorkItem.first_brief_at.is_(None),
            GithubWorkItem.dispatch_status == row.dispatch_status,
            GithubWorkItem.dispatch_nonce.is_not_distinct_from(row.dispatch_nonce),
            GithubWorkItem.dispatch_attempt == row.dispatch_attempt,
        ).execution_options(synchronize_session=False)
        if answer == "started" or row.dispatch_status != "pending" or row.dispatch_nonce is None:
            await db.execute(unchanged.values(first_brief_at=moment))
            continue
        # The next poll would send this one again.
        now = datetime.utcnow()
        escalated = await db.execute(unchanged.values(
            first_brief_at=moment, dispatch_status="escalated", escalation_reason="launch_outcome_unknown",
            recovery_escalated_at=now, pending_reason=None, status_note=NOTE, updated_at=now))
        if escalated.rowcount == 1:
            await audit.record_event(
                db, event_kind="work_lifecycle", source="database.init_db", occurred_at=now,
                actor=audit.derive_actor(actor_kind="system"), item_id=row.id, scope_id=row.scope_id,
                before_values={"dispatch_status": "pending"},
                after_values={"dispatch_status": "escalated", "active_scope_revision": row.active_scope_revision},
                context_snapshot={"launch_attempt": audit.launch_attempt_key(row.id, row.launch_id)},
                action_outcome="applied", sanitized_reason="launch_outcome_unknown",
                correlation_id=f"start-evidence:{row.id}:{row.dispatch_attempt}")
