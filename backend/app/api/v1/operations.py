"""Operations findings: stuck states and silent background failures the factory found in itself (#941)."""
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import require_operator, require_route_authority
from app.database import get_db
from app.models.database import HostGap, HostGapTeam, HostHold, HostHoldException, HostLevel, HostReading
from app.models.schemas import GithubRateLimitStatus
from app.services import factory_audit_service as audit, host_settings, host_sign_of_life
from app.services.host_levels import ExceptionRefused, host_levels
from app.services.host_monitoring_storage import (REPORT_GAP_TEAMS, REPORT_GAPS, REPORT_ROWS, REPORT_SERIES,
                                                  REPORT_STEP_SECONDS, report_readings, take_folders)
from app.services.host_reader import STALE_SECONDS, host_reader
from app.services.host_time_away import teams_in_use
from app.services.instance_identity import read_factory_instance_id
from app.services.memory_diagnostics import read_diagnostic_samples
from app.services.operations_health_service import operations_health_service
from app.services.supervisor_sessions.service import is_admin_without_phone
from app.services.team_directors_service import serialize_policy_write

# Under /health on purpose: it is the detail behind the health fields, and the factory pages keep "operations" out
# of the paths they read.
router = APIRouter(prefix="/health", tags=["Operations"])


@router.get("/memory-diagnostics", dependencies=[Depends(require_operator)], response_class=Response)
def memory_diagnostics_log() -> Response:
    return Response(
        read_diagnostic_samples(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store"},
    )


class OperationsFindingResponse(BaseModel):
    id: int
    kind: str
    subject: str
    scope_id: Optional[int] = None
    work_item_id: Optional[int] = None
    detail: str
    status: str
    occurrences: int
    first_seen_at: datetime
    last_seen_at: datetime
    resolved_at: Optional[datetime] = None
    notified_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class HostProblemResponse(BaseModel):
    level: Literal["warning", "critical"]
    holding: bool


class OperationsFindingsResponse(BaseModel):
    health: str
    reasons: list[str]
    open_findings: Optional[int] = None
    github_rate_limit: GithubRateLimitStatus | None = None
    host_problem: HostProblemResponse | None = None
    findings: list[OperationsFindingResponse]


@router.get("/findings", response_model=OperationsFindingsResponse)
async def list_operations_findings(
    limit: int = Query(50, ge=1, le=200), db: AsyncSession = Depends(get_db)
) -> OperationsFindingsResponse:
    """Open findings first, then the most recently resolved. Read-only and public-safe."""
    health = await operations_health_service.health()
    rows = await operations_health_service.findings(db, limit=limit)
    return OperationsFindingsResponse(
        **health, findings=[OperationsFindingResponse.model_validate(row) for row in rows])


def _host_settings_response(response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    policy = host_settings.describe()
    response.headers["ETag"] = policy["policy_revision"]
    readings = host_reader.readings()
    policy["automatic_folders"] = None if readings is None else [
        {"role": folder.role, "path": str(folder.path) if folder.path else None}
        for row in readings for folder in row.disk.folders if folder.role != "added"]
    return policy


@router.get("/host/settings")
async def get_host_settings(response: Response, db: AsyncSession = Depends(get_db)):
    # The protected read also checks that the database is available.
    await read_factory_instance_id(db)
    return _host_settings_response(response)


@router.patch("/host/settings", dependencies=[Depends(require_route_authority)],
              openapi_extra={"requestBody": {"required": True, "content": {"application/json": {
                  "schema": {"type": "object"}}}}})
async def update_host_settings(request: Request, response: Response, db: AsyncSession = Depends(get_db),
                               if_match: str | None = Header(None)):
    # Framework validation errors can echo the body, which now carries a write-only secret.
    try:
        patch = await request.json()
        if not isinstance(patch, dict):
            raise ValueError
    except ValueError:
        raise HTTPException(422, detail="invalid host settings", headers={"Cache-Control": "no-store"}) from None
    try:
        address = host_settings.sign_of_life_url()
        await host_settings.change(db, patch, expected_revision=if_match)
        if host_settings.sign_of_life_url() != address:
            host_sign_of_life.forget_sent()
        return _host_settings_response(response)
    except host_settings.PolicyChanged as error:
        raise HTTPException(409, detail=str(error), headers={"Cache-Control": "no-store"}) from error
    except host_settings.InvalidPolicy as error:
        raise HTTPException(422, detail=str(error), headers={"Cache-Control": "no-store"}) from None
    except Exception as error:
        # Even a limits-only change writes the entire stored policy, including the secret.
        # Maintain the retryable busy-database result without logging a driver exception.
        from app.services.sqlite_busy_retry import is_sqlite_busy
        if is_sqlite_busy(error):
            raise HTTPException(503, detail="database_busy", headers={"Retry-After": "1", "Cache-Control": "no-store"}) from None
        # A driver failure can contain the supplied value even with hidden SQL parameters.
        raise HTTPException(503, detail="Host settings could not be saved.",
                            headers={"Cache-Control": "no-store"}) from None


@router.post("/host/sign-of-life/test", dependencies=[Depends(require_route_authority)])
async def test_sign_of_life(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"ok": await host_sign_of_life.call(host_settings.sign_of_life_url())}


class HostExceptionRequest(BaseModel):
    source_key: str
    reason: str


_EXCEPTION_REFUSALS = {
    "restoring": "The factory still reads the host after its start. Try again in a minute.",
    "exception_running": "New work already starts despite this problem.",
    "no_hold": "This problem does not hold new work now.",
}
_NOT_AN_ADMIN_NOW = "Only a signed-in admin can do this. A phone or a key cannot."


async def _require_admin_now(db: AsyncSession, principal) -> None:
    """A person who is an admin at this moment and does not use a phone. The locks last until the commit."""
    allowed = principal.credential == "session"
    if allowed:
        await serialize_policy_write(db)
        allowed = await is_admin_without_phone(db, principal)
    if not allowed:
        raise HTTPException(403, detail={"code": "admin_required", "message": _NOT_AN_ADMIN_NOW})


@router.post("/host/exceptions", status_code=201)
async def start_host_exception(body: HostExceptionRequest, response: Response, db: AsyncSession = Depends(get_db),
                               principal=Depends(require_route_authority)):
    """Let new work start despite one problem: until it ends, for 4 hours at most (#3705)."""
    response.headers["Cache-Control"] = "no-store"
    try:
        granted = await host_levels.start_exception(
            db, (body.source_key, body.reason), audit.derive_actor(actor_kind="operator"),
            lambda session: _require_admin_now(session, principal))
    except ExceptionRefused as error:
        raise HTTPException(409, detail=_EXCEPTION_REFUSALS[str(error)], headers={"Cache-Control": "no-store"}) from error
    return {"id": granted.id, "source_key": body.source_key, "reason": body.reason, "expires_at": granted.expires_at}


@router.delete("/host/exceptions/{exception_id}", status_code=204)
async def end_host_exception(exception_id: UUID, db: AsyncSession = Depends(get_db),
                             principal=Depends(require_route_authority)):
    await db.commit()  # the check starts a transaction of its own, with a write first
    await _require_admin_now(db, principal)
    # The problem holds work again from here on, also when the database refuses the rest.
    ended = host_levels.end_exception(exception_id, audit.derive_actor(actor_kind="operator"))
    await db.commit()
    await host_levels.store_ended_exceptions()
    if not ended:
        raise HTTPException(404, detail="This exception does not run any more.", headers={"Cache-Control": "no-store"})


@router.get("/host")
async def get_host_report(response: Response, db: AsyncSession = Depends(get_db), summary: bool = False):
    response.headers["Cache-Control"] = "no-store"
    factory_id = await read_factory_instance_id(db)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    current = host_reader.readings()
    main_disk = next((row.disk.device for row in current or () if row.disk.main), None)
    if summary:
        readings, left_out = await _recent_host_readings(db, factory_id, now, main_disk)
        return _current_host_report({"readings": readings, "observed_at": now}, current, left_out)
    report = {"step_seconds": REPORT_STEP_SECONDS}
    report["readings"], left_out = await report_readings(db, factory_id, now=now, main_disk=main_disk)
    # What holds or still counts comes first, then the newest.
    for name, model, order in (
            ("levels", HostLevel, (HostLevel.level != "critical", HostLevel.started_at.desc())),
            ("holds", HostHold, (HostHold.started_at.desc(),)),
            ("exceptions", HostHoldException,
             (HostHoldException.expires_at <= now, HostHoldException.granted_at.desc())),
            ("gaps", HostGap, (HostGap.id.desc(),))):
        own = model.factory_id == factory_id
        limit = REPORT_GAPS if model is HostGap else REPORT_ROWS
        report[name] = list(await db.scalars(select(model).where(own).order_by(*order).limit(limit)))
        # An entry can end between the list and its count.
        left_out[name] = max(0, await db.scalar(select(func.count()).select_from(model).where(own)) - len(report[name]))
    recent = (select(HostGap.id).where(HostGap.factory_id == factory_id)
              .order_by(HostGap.id.desc()).limit(REPORT_GAPS).subquery())
    ranked = (select(HostGapTeam.gap_id, HostGapTeam.preset_id, HostGapTeam.started_at, HostGapTeam.reminder,
                     func.row_number().over(partition_by=HostGapTeam.gap_id, order_by=HostGapTeam.preset_id)
                     .label("position"))
              .join(recent, recent.c.id == HostGapTeam.gap_id).subquery())
    teams = await db.execute(select(ranked.c.gap_id, ranked.c.preset_id, ranked.c.started_at, ranked.c.reminder)
                             .where(ranked.c.position <= REPORT_ROWS)
                             .order_by(ranked.c.gap_id.desc(), ranked.c.preset_id).limit(REPORT_GAP_TEAMS))
    rows = teams.mappings().all()
    in_use = await teams_in_use(db, {row["preset_id"] for row in rows if row["started_at"] is None})
    report["gap_teams"] = [dict(row) | {"needs_start": row["started_at"] is None and row["preset_id"] in in_use}
                           for row in rows]
    stored_teams = select(func.count()).select_from(HostGapTeam).join(HostGap).where(HostGap.factory_id == factory_id)
    left_out["gap_teams"] = max(0, await db.scalar(stored_teams) - len(report["gap_teams"]))
    # A team that waits after the newest restart of the computer must not hide behind a limit (#3723).
    restart = await db.scalar(select(func.max(HostGap.id)).where(HostGap.factory_id == factory_id, HostGap.kind == "computer"))
    unstarted = set(await db.scalars(select(HostGapTeam.preset_id)
                                     .where(HostGapTeam.gap_id == restart, HostGapTeam.started_at.is_(None))))
    hidden = unstarted - {row["preset_id"] for row in rows if row["gap_id"] == restart}
    left_out["waiting_teams"] = len(await teams_in_use(db, hidden)) if hidden else 0
    report["sign_of_life"] = host_sign_of_life.state(host_settings.sign_of_life_url())
    return _current_host_report(report, current, left_out)


async def _recent_host_readings(db, factory_id, now: datetime, main_disk: str | None) -> tuple[list[dict], dict]:
    """Only the newest stored sample of recent disk, memory and swap series for the Overview."""
    recent = (select(HostReading.source_key, HostReading.kind, HostReading.observed_at, HostReading.values, HostReading.id,
                     func.row_number().over(partition_by=(HostReading.kind, HostReading.source_key),
                                            order_by=HostReading.id.desc()).label("rank"))
              .where(HostReading.factory_id == factory_id, HostReading.kind.in_(("disk", "memory", "swap")),
                     HostReading.observed_at >= now - timedelta(seconds=STALE_SECONDS)).subquery())
    priority = case((recent.c.kind == "memory", 0), (recent.c.kind == "swap", 1),
                    (recent.c.source_key == main_disk, 2), else_=3)
    rows = (await db.execute(select(recent.c.source_key, recent.c.kind, recent.c.observed_at, recent.c["values"],
                                    func.count().over().label("all_series"))
                             .where(recent.c.rank == 1).order_by(priority, recent.c.id.desc()).limit(REPORT_SERIES)
                             )).mappings().all()
    readings, room, folders_left_out = [], REPORT_ROWS, 0
    for row in rows:
        values = row["values"] if row["observed_at"] <= now else None
        if values and "folders" in values:
            folders, room, more = take_folders(values["folders"], room)
            values, folders_left_out = values | {"folders": folders}, folders_left_out + more
        readings.append({"source_key": row["source_key"], "kind": row["kind"], "observed_at": row["observed_at"],
                         "values": values})
    all_series = rows[0]["all_series"] if rows else 0
    return readings, {"series": all_series - len(readings), "folders": folders_left_out}


def _current_host_report(report: dict, current, left_out: dict) -> dict:
    # The in-memory levels and holds are authoritative if a recent persistence attempt failed.
    levels = sorted(host_levels.levels().items(), key=lambda item: item[1].started_at, reverse=True)
    levels.sort(key=lambda item: item[1].level != "critical")
    report["current_levels"] = [{"source_key": key[0], "reason": key[1], "level": level.level,
                                 "started_at": level.started_at} for key, level in levels[:REPORT_ROWS]]
    disks = None if current is None else sorted(current, key=lambda row: not row.disk.main)
    report["current_readings"], room, folders_left_out = None, REPORT_ROWS, 0
    if disks is not None:
        report["current_readings"] = []
        for row in disks[:REPORT_SERIES]:
            folders, room, more = take_folders([[folder.role, folder.path] for folder in row.disk.folders], room)
            folders_left_out += more
            report["current_readings"].append(
                {"source_key": row.disk.device, "main": row.disk.main, "folders": folders,
                 "values": row.space._asdict() if row.space else None,
                 "error": None if row.space else "cannot be read"})
    current_holds = host_levels.holds()
    held = sorted(current_holds.held)
    report["current_holds"] = {
        "restoring": current_holds.restoring, "held": held[:REPORT_ROWS],
        "excepted": [{"id": granted.id, "source_key": key[0], "reason": key[1], "expires_at": granted.expires_at}
                     for key, granted in sorted(host_levels.exceptions().items())]}
    report["left_out"] = left_out | {
        "current_folders": folders_left_out, "current_readings": max(0, len(disks or ()) - REPORT_SERIES),
        "current_levels": len(levels) - len(report["current_levels"]),
        "current_holds": len(held) - len(report["current_holds"]["held"])}
    return report
