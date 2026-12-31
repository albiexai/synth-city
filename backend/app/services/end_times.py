"""The one rule for every end time that waits for the factory (#3450).

The time in which the factory was away does not count. ``host_time_away`` adds a gap to the open end times in the
transaction that stores the gap. Until then nothing is credited, and nothing past its end time is decided: a request
is refused for the moment, and a pass waits. In doubt an end time gets no extra time.

Not for the end of a credential or of a sign-in: these do not wait for this computer.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select

from app.config import settings
from app.models.database import FactoryInstance, GithubAttemptScopeRevision, GithubWorkItem, HostGap

STORE_SECONDS = 5
reader = None  # the ``TimeAway`` of the running controller


def gap_waits() -> bool:
    """A gap is not stored yet, or the controller has not learned yet how long it was away."""
    return reader is not None and reader.gap_waits()


def observe_host_hold(held: bool) -> None:
    if reader is not None:
        reader.observe_host_hold(held)


def ended(end: datetime | None, now: datetime) -> bool:
    """For a request about something with an end time. Refused for the moment when a gap can still move that end."""
    if end is None or end > now:
        return False
    floor = reader.host_floor() if reader is not None else None
    if gap_waits() or (floor is not None and end > floor):
        raise HTTPException(503, "database_busy", headers={"Retry-After": "1"})
    return True


def open_after(now: datetime) -> datetime:
    """For a query that reserves something: while a gap waits, nothing has ended."""
    if gap_waits():
        return datetime.min
    floor = reader.host_floor() if reader is not None else None
    return min(now, floor) if floor is not None else now


async def all_stored(*, host_credit: bool = False) -> bool:
    """For a pass, before it ends anything: try to store a gap that waits. The pass can hold a row that the store
    needs, so it does not wait without a limit. The store goes on when the pass stops waiting."""
    if gap_waits() or (host_credit and reader is not None and reader.host_floor() is not None):
        await asyncio.wait({asyncio.ensure_future(reader.check())}, timeout=STORE_SECONDS)
    return not gap_waits() and (not host_credit or reader is None or not reader.host_credit_pending())


async def stored_gaps(db, since: datetime) -> list[tuple[datetime, datetime]]:
    """Only those with a proven start: without it, nobody knows which work the gap interrupted."""
    return [tuple(row) for row in await db.execute(select(HostGap.started_at, HostGap.ended_at).where(
        HostGap.factory_id == select(FactoryInstance.instance_id).scalar_subquery(), HostGap.ended_at > since,
        HostGap.start_proven.is_(True)))]


def lost_since(gaps: list[tuple[datetime, datetime]], moment: datetime) -> timedelta:
    return sum((ended - max(started, moment) for started, ended in gaps if ended > moment), timedelta())


async def credit_open_end_times(db, began: datetime, newest: datetime, lost: timedelta, *, during_hold=False):
    """Only deadlines that were live and provably established in the relevant interval receive credit."""
    from app.services.github_dispatch_service import HANDOFF_QUEUE_TTL

    def addition(end: datetime, window: timedelta) -> timedelta:
        # A deadline created during a proven hold gets only the portion since it was set.
        return min(lost, newest + window - end) if during_hold else lost

    item, revision = GithubWorkItem, GithubAttemptScopeRevision
    lifetime = timedelta(seconds=settings.github_continuation_proposal_expiry_seconds)
    for queued in await db.scalars(select(item).where(item.handoff_state == "queued", item.handoff_expires_at > began,
            item.handoff_expires_at <= newest + HANDOFF_QUEUE_TTL).order_by(item.id).with_for_update()):
        queued.handoff_expires_at += addition(queued.handoff_expires_at, HANDOFF_QUEUE_TTL)
    for waiting in await db.scalars(select(revision).where(revision.status.in_(("proposed", "approved")),
            revision.acknowledged_at.is_(None), revision.expires_at > began,
            revision.expires_at <= newest + lifetime).order_by(revision.id).with_for_update()):
        waiting.expires_at += addition(waiting.expires_at, lifetime)
    await db.flush()
