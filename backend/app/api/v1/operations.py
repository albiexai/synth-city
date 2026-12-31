"""Operations findings: stuck states and silent background failures the factory found in itself (#941)."""
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import require_operator, require_route_authority
from app.database import get_db
from app.models.database import HostGap, HostGapTeam, HostHold, HostHoldException, HostLevel, HostReading
from app.models.schemas import GithubRateLimitStatus
from app.services import host_settings, host_sign_of_life
from app.services.host_levels import host_levels
from app.services.host_monitoring_storage import CLOCKS_KIND
from app.services.host_reader import host_reader
from app.services.instance_identity import read_factory_instance_id
from app.services.memory_diagnostics import read_diagnostic_samples
from app.services.operations_health_service import operations_health_service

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


class OperationsFindingsResponse(BaseModel):
    health: str
    reasons: list[str]
    open_findings: Optional[int] = None
    github_rate_limit: GithubRateLimitStatus | None = None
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
        await host_settings.change(db, patch, expected_revision=if_match)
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


@router.get("/host")
async def get_host_report(response: Response, db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    factory_id = await read_factory_instance_id(db)
    readings = await db.execute(select(HostReading.source_key, HostReading.kind, HostReading.observed_at,
                                       HostReading.values).where(HostReading.factory_id == factory_id,
                                                                 HostReading.kind != CLOCKS_KIND)
                                .order_by(HostReading.observed_at))
    report = {"readings": [dict(row) | ({"error": "cannot be read"} if row["kind"] == "disk" and row["values"] is None else {})
                           for row in readings.mappings()]}
    for name, model in (("levels", HostLevel), ("holds", HostHold), ("exceptions", HostHoldException), ("gaps", HostGap)):
        report[name] = list(await db.scalars(select(model).where(model.factory_id == factory_id)))
    teams = await db.execute(select(HostGapTeam.gap_id, HostGapTeam.preset_id, HostGapTeam.started_at,
                                    HostGapTeam.reminder).join(HostGap).where(HostGap.factory_id == factory_id))
    report["gap_teams"] = list(teams.mappings())
    # The in-memory levels and holds are authoritative if a recent persistence attempt failed.
    report["current_levels"] = [{"source_key": key[0], "reason": key[1], "level": level.level,
                                 "started_at": level.started_at} for key, level in host_levels.levels().items()]
    current_readings = host_reader.readings()
    report["current_readings"] = None if current_readings is None else [
        {"source_key": row.disk.device, "main": row.disk.main,
         "folders": [[folder.role, folder.path] for folder in row.disk.folders],
         "values": row.space._asdict() if row.space else None,
         "error": None if row.space else "cannot be read"} for row in current_readings]
    current_holds = host_levels.holds()
    report["current_holds"] = {"restoring": current_holds.restoring, "held": sorted(current_holds.held)}
    return report
