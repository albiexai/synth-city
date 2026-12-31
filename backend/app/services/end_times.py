"""The one rule for every end time that waits for the factory (#3450).

The time in which the factory was away does not count. ``host_time_away`` adds a gap to the stored end times in the
transaction that stores the gap. Compare such an end time with ``clock(now)``, which knows a gap before it is stored.
In doubt an end time gets no extra time.

Not for the end of a credential or of a sign-in: these do not wait for this computer.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select

from app.models.database import FactoryInstance, HostGap

reader = None  # the ``TimeAway`` of the running controller


def clock(now: datetime) -> datetime:
    """``now`` without a gap that is found and not stored yet. Take it before you read the end time."""
    return now if reader is None else reader.end_time_clock(now)


def unknown() -> bool:
    """The controller has not learned yet how long it was away. Then nothing may end by itself."""
    return reader is not None and reader.start_unknown()


async def stored_gaps(db, since: datetime) -> list[tuple[datetime, datetime]]:
    return [tuple(row) for row in await db.execute(select(HostGap.started_at, HostGap.ended_at).where(
        HostGap.factory_id == select(FactoryInstance.instance_id).scalar_subquery(), HostGap.ended_at > since))]


def lost_since(gaps: list[tuple[datetime, datetime]], moment: datetime) -> timedelta:
    return sum((ended - max(started, moment) for started, ended in gaps if ended > moment), timedelta())
