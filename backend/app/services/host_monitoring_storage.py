"""Persistence rules for host readings and startup controls."""
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import BigInteger, and_, case, cast, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.database import HostHold, HostHoldException, HostReading
from app.services import factory_audit_service as audit
from app.services.instance_identity import read_factory_instance_id


READING_RETENTION = timedelta(hours=48)
STARTUP_HOLD_MAX_AGE = timedelta(minutes=10)
CLOCKS_KIND = "clocks"  # the last note of the clocks (#3448): one row, needed also after a longer time away


# The limits of the report (#3687). The database applies those of the readings, so it sends no more.
REPORT_STEP_SECONDS = 1800  # one point for each disk or other source and half hour
REPORT_POINTS = 97  # 48 hours of half hours, with a part of one at each end
REPORT_SERIES = 32
REPORT_ROWS = 200  # also the folders of one list, and the teams of one gap
REPORT_GAPS, REPORT_GAP_TEAMS = 50, 500
_SUM, _MAX = (func.sum, "as_integer"), (func.max, "as_float")
_MERGED = {  # kind: the fields of one point, as (name in the report, stored name, (function, type))
    "response": (("requests", "requests", _SUM), ("max_minute_p95_ms", "p95_ms", _MAX),
                 ("max_ms", "max_ms", _MAX), ("loop_delay_max_ms", "loop_delay_max_ms", _MAX)),
    "mail_call_counts": (("calls", "calls", _SUM), ("timeouts", "timeouts", _SUM)),
}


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
    ).returning(HostHoldException.id, HostHoldException.expires_at, HostHoldException.reason))
    for exception_id, expires_at, condition in ended:
        end = {"event_kind": "host_hold_exception_ended_on_start"} if expires_at > now else {
            # It expired while the factory was off: the same event as in a running factory, noticed only now.
            "event_kind": "host_hold_exception_ended", "sanitized_reason": "expired",
            "fact_source": HostHoldException.__tablename__, "fact_time": expires_at,
            "before_values": {"host_condition": condition}}
        await audit.record_event(
            db, source=__name__, occurred_at=now, actor=audit.derive_actor(actor_kind="system"),
            action_outcome="applied", correlation_id=str(exception_id), **end,
        )

    cutoff = now - STARTUP_HOLD_MAX_AGE
    await db.execute(delete(HostHold).where(HostHold.factory_id == factory_id, HostHold.last_read_at < cutoff))
    await prune_host_readings(db, factory_id, now=now)
    return list(await db.scalars(select(HostHold).where(HostHold.factory_id == factory_id)))


def take_folders(folders: list, room: int) -> tuple[list, int, int]:
    """The folders that fit, the room that stays and the number left out."""
    taken = folders[:room]
    return taken, room - len(taken), len(folders) - len(taken)


async def report_readings(db: AsyncSession, factory_id: UUID, *, now: datetime,
                          main_disk: str | None) -> tuple[list[dict], dict]:
    """The points of the last 48 hours and what they leave out, with one statement.
    A point is the worst sample of its half hour: the least free space or the highest pressure. The newest point
    also has the latest sample. Response times show the highest values of the minutes, counts show sums.
    """
    shown = (HostReading.factory_id == factory_id, HostReading.kind != CLOCKS_KIND,
             HostReading.observed_at >= _utc_for_storage(now) - READING_RETENTION)
    # The last stored row counts as the newest, so that a clock that was set back hides nothing new.
    series = (select(HostReading.source_key, HostReading.kind, func.max(HostReading.id).label("newest_id"),
                     func.count().label("stored"))
              .where(*shown).group_by(HostReading.source_key, HostReading.kind).subquery())
    priority = case(
        (series.c.kind == "response", 0), (series.c.kind == "mail_call_counts", 1),
        (or_(series.c.source_key == main_disk, HostReading.values["main"].as_boolean()), 2), else_=3)
    chosen = (select(series.c.source_key, series.c.kind, series.c.newest_id, priority.label("priority"),
                     func.count().over().label("all_series"), func.sum(series.c.stored).over().label("all_rows"))
              .join(HostReading, HostReading.id == series.c.newest_id)
              .order_by(priority, series.c.newest_id.desc()).limit(REPORT_SERIES).subquery())

    half_hour = cast(func.extract("epoch", HostReading.observed_at), BigInteger) // REPORT_STEP_SECONDS
    step = {"partition_by": (HostReading.source_key, HostReading.kind, half_hour)}
    worst = func.coalesce(HostReading.values["free_bytes"].as_float(),
                          -HostReading.values[("some", "avg60")].as_float())  # the lowest is the worst
    ranked = (select(
        HostReading.id, chosen,
        # A sample that could not be read never hides one with values.
        func.row_number().over(**step, order_by=(worst.is_(None), worst, HostReading.id.desc())).label("pick"),
        func.count().over(**step).label("samples"), func.max(HostReading.id).over(**step).label("step_end"),
        # CASE: only the rows of the kind of a field are parsed for it.
        *(merge(case((HostReading.kind == kind, getattr(HostReading.values[stored], kind_of)()))).over(**step).label(name)
          for kind, fields in _MERGED.items() for name, stored, (merge, kind_of) in fields))
        .join(chosen, and_(HostReading.source_key == chosen.c.source_key, HostReading.kind == chosen.c.kind))
        .where(*shown).subquery())
    points = (select(ranked, func.row_number().over(
        partition_by=(ranked.c.source_key, ranked.c.kind), order_by=ranked.c.step_end.desc()).label("age"))
        .where(ranked.c.pick == 1).subquery())
    newest = aliased(HostReading)
    rows = (await db.execute(
        select(points, HostReading.observed_at, HostReading.values,
               newest.observed_at.label("latest_at"), newest.values.label("latest_values"))
        .join(HostReading, HostReading.id == points.c.id)
        .outerjoin(newest, and_(newest.id == points.c.newest_id, points.c.age == 1, points.c.kind.not_in(tuple(_MERGED))))
        .where(points.c.age <= REPORT_POINTS).order_by(HostReading.observed_at, HostReading.id))).mappings().all()

    latest, room, folders_left_out = {}, REPORT_ROWS, 0
    for row in sorted((row for row in rows if row["latest_at"]), key=lambda row: (row["priority"], -row["newest_id"])):
        values = row["latest_values"]
        if values and "folders" in values:
            folders, room, more = take_folders(values["folders"], room)
            values, folders_left_out = values | {"folders": folders}, folders_left_out + more
        latest[row["source_key"]] = {"observed_at": row["latest_at"], "values": values}

    readings = []
    for row in rows:
        values = row["values"]
        if row["kind"] in _MERGED:
            values = {name: row[name] for name, _, _ in _MERGED[row["kind"]]}
        elif values:
            values = {name: value for name, value in values.items() if name != "folders"}
        point = {"source_key": row["source_key"], "kind": row["kind"], "observed_at": row["observed_at"],
                 "values": values, "samples": row["samples"]}
        if values is None:
            point["error"] = "cannot be read"
        if row["latest_at"]:
            point["latest"] = latest[row["source_key"]]
        readings.append(point)
    all_series, all_rows = (rows[0]["all_series"], int(rows[0]["all_rows"])) if rows else (0, 0)
    return readings, {"readings": all_rows - len(readings), "series": max(0, all_series - REPORT_SERIES),
                      "folders": folders_left_out}
