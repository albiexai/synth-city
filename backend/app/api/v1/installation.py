"""Guarded installation check reads and refresh."""
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException

from app.api.v1.deps import require_operator_for_file_access, require_operator_for_writes
from app.services.installation import engine, runner

router = APIRouter(prefix="/installation", tags=["Installation"])


@router.get("/checks", dependencies=[Depends(require_operator_for_file_access)])
async def read_installation_checks():
    return {"results": engine.check_cache.results(datetime.now(UTC))}


@router.post("/checks/refresh", dependencies=[Depends(require_operator_for_writes)])
async def refresh_installation_checks():
    results = await runner.installation_runner.refresh()
    if results is None:
        raise HTTPException(status_code=503, detail="installation_checks_unknown")
    return {"results": results}
