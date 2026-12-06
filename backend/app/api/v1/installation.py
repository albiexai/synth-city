"""Guarded installation check reads, settings in force and refresh."""
import asyncio
import os
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException

from app.api.v1.deps import require_operator_for_file_access, require_operator_for_writes
from app.config import Settings, settings
from app.services.installation import runner, settings_view
from app.services.installation.layout import load_layout

router = APIRouter(prefix="/installation", tags=["Installation"])


def _counts(results) -> dict[str, int]:
    # A recommended check that fails is a warning: only required failures block.
    return {
        "required_failing": sum(row.state == "fail" and row.severity == "required" for row in results),
        "unknown": sum(row.state == "unknown" for row in results),
        "warn": sum(row.state == "warn" or (row.state == "fail" and row.severity != "required") for row in results),
        "pass": sum(row.state == "pass" for row in results),
    }


async def _layout():
    layout = runner.installation_runner.layout
    if layout is not None:
        return layout
    try:  # before the first run: a read of the layout file only
        return await asyncio.wait_for(asyncio.to_thread(load_layout), timeout=10)
    except Exception:  # noqa: BLE001 - the page then shows no layout
        return None


@router.get("/checks", dependencies=[Depends(require_operator_for_file_access)])
async def read_installation_checks():
    cache_state, results = runner.installation_runner.cached_checks()
    layout = await _layout()
    return {
        "mode": layout.layout.mode if layout else None,
        "layout": {
            "source": layout.source if layout else None,
            "path": str(layout.path) if layout and layout.path else None,
            "errors": list(layout.errors) if layout else [],
        },
        "cache_state": cache_state,
        "checked_at": max((row.checked_at for row in results), default=None),
        "interval_seconds": settings.installation_check_interval_seconds,
        "counts": _counts(results),
        "results": results,
    }


@router.get("/settings", dependencies=[Depends(require_operator_for_file_access)])
async def read_installation_settings():
    # One read of .env serves the file state and every comparison.
    report = await asyncio.to_thread(
        settings_view.settings_report, settings, dict(os.environ), Path(Settings.model_config["env_file"]),
    )
    return {
        "dotenv": report.dotenv,
        "invalid_fields": report.invalid_fields,
        "restart_needed": sum(row.restart_needed for row in report.rows),
        "rows": report.rows,
    }


@router.post("/checks/refresh", dependencies=[Depends(require_operator_for_writes)])
async def refresh_installation_checks():
    results = await runner.installation_runner.refresh()
    if results is None:
        raise HTTPException(status_code=503, detail="installation_checks_unknown")
    return {"results": results}
