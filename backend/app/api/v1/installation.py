"""Guarded installation reads and one-click fixes."""
import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import agent_teams
from app.api.v1.deps import require_operator, require_operator_for_file_access
from app.api.v1.read_authority import is_admin_read_session
from app.config import Settings, settings
from app.database import get_db
from app.services import factory_audit_service as audit
from app.services import connect_phone
from app.services.installation import fixes, runner, settings_view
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
async def read_installation_checks(request: Request = None):
    cache_state, results = runner.installation_runner.cached_checks()
    layout = await _layout()
    response = {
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
    key_configured = bool(settings.operator_token)
    # The route dependency validates a supplied legacy key when configured.
    if request is not None and (
        is_admin_read_session(request)
        or (key_configured and request.headers.get("x-synth-city-operator-token"))
    ):
        response["operator_key_configured"] = key_configured
    return response


@router.get("/connect-phone")
async def read_connect_phone(response: Response, db: AsyncSession = Depends(get_db)):
    """#2129: the text and the QR code that add this factory to the Android app. Nothing when a condition fails.

    No Director-key dependency: the route returns no file content, and the browser sends the key only on some reads.
    With sign-in on, the admin read class (read_authority.py) lets only an admin in. With sign-in off, the answer is
    always {available: false}.
    """
    response.headers["Cache-Control"] = "no-store"
    payload = await connect_phone.connect_phone_payload(db)
    if payload is None:
        return {"available": False}
    return {"available": True, "payload": payload, "svg": connect_phone.render_svg(payload)}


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


@router.post("/checks/refresh")
async def refresh_installation_checks():
    results = await runner.installation_runner.refresh()
    if results is None:
        raise HTTPException(status_code=503, detail="installation_checks_unknown")
    return {"results": results}


@router.get("/fixes/{action_id}", dependencies=[Depends(require_operator)])
async def preview_installation_fix(
    action_id: str,
    preview: Literal["1"] = "1",
    db: AsyncSession = Depends(get_db),
):
    action = await fixes.resolve_action(db, action_id)
    return {"action_id": action_id, "description": action.description, "scope_id": action.scope_id}


@router.post("/fixes/{action_id}")
async def apply_installation_fix(action_id: str, db: AsyncSession = Depends(get_db)):
    action = await fixes.resolve_action(db, action_id)
    # Refresh updates process state and may write findings in a separate
    # transaction. Commit the attribution before either operation runs.
    await audit.record_event(
        db, event_kind="installation_fix", source=f"installation.{action.name}",
        occurred_at=datetime.now(UTC), actor=audit.derive_actor(actor_kind="operator"),
        scope_id=action.scope_id, action_outcome="accepted",
    )
    await db.commit()
    if action.scope_id is None:
        result = await refresh_installation_checks()
    else:
        result = await agent_teams.evaluate_activation_readiness(action.scope_id, db)
    return {"action_id": action_id, "result": result}
