"""Persistence rules for host readings and startup controls."""
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import HostHold, HostHoldException, HostReading
from app.services import factory_audit_service as audit
from app.services.instance_identity import read_factory_instance_id


READING_RETENTION = timedelta(hours=48)
STARTUP_HOLD_MAX_AGE = timedelta(minutes=10)
CLOCKS_KIND = "clocks"  # the last note of the clocks (#3448): one row, needed also after a longer time away


def _utc_for_storage(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.utcoffset() is not None else value


async def prune_host_readings(db: AsyncSession, factory_id: UUID, *, now: datetime) -> None:
    """Remove only this factory's readings older than the retention window. The last note of the clocks stays."""
    await db.execute(delete(HostReading).where(
        HostReading.factory_id == factory_id, HostReading.kind != CLOCKS_KIND,
        HostReading.observed_at < _utc_for_storage(now) - READING_RETENTION,
    ))


async def prepare_host_monitoring_start(db: AsyncSession, *, now: datetime) -> list[HostHold]:
    """Load retained holds and end exceptions in the caller's startup transaction.

    The caller must commit before enabling new work and take a fresh reading
    before using the retained holds to make a dispatch decision.
    """
    now = _utc_for_storage(now)
    factory_id = await read_factory_instance_id(db)
    ended = await db.execute(delete(HostHoldException).where(
        HostHoldException.factory_id == factory_id,
    ).returning(HostHoldException.id, HostHoldException.expires_at))
    for exception_id, expires_at in ended:
        if expires_at > now:
            await audit.record_event(
                db, event_kind="host_hold_exception_ended_on_start", source=__name__,
                occurred_at=now, actor=audit.derive_actor(actor_kind="system"),
                action_outcome="applied", correlation_id=str(exception_id),
            )

    cutoff = now - STARTUP_HOLD_MAX_AGE
    await db.execute(delete(HostHold).where(HostHold.factory_id == factory_id, HostHold.last_read_at < cutoff))
    await prune_host_readings(db, factory_id, now=now)
    return list(await db.scalars(select(HostHold).where(HostHold.factory_id == factory_id)))
