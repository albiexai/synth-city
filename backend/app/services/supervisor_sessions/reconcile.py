"""Re-verify managed Supervisor sessions at controller startup and during operation."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import FactoryUser, SupervisorSession
from app.services import factory_audit_service as audit
from app.services.host_sign_of_life import progress as loop_progress
from app.services.agent_activity_service import _new_codex_rollout, recognize_native_input_wait
from app.services.agent_bridge import spawn
from app.services.factory_supervisor import lock_registered_actor, sync_factory_supervisor
from app.services.installation.layout import load_layout
from app.services.operations_health_service import operations_health_service
from app.services.team_directors_service import serialize_policy_write

from . import pane_hub, service
from .private_folders import forget_cached_summaries
from .tmux import PaneProbe


logger = logging.getLogger(__name__)
_LAUNCH_TIMEOUT = timedelta(seconds=60)
_ORPHAN_PANE = "launch_incomplete_orphan_pane"


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _capture_codex_id(record: SupervisorSession, probe: PaneProbe, now: datetime) -> str | None:
    if record.pane_pid is None or record.started_at is None or not record.checkout_path:
        return None
    try:
        rollout = _new_codex_rollout(record.pane_pid, record.checkout_path, _utc(now), _utc(record.started_at))
        if rollout and service.pane_matches(record, probe, probe.panes(), probe.boot_id()):
            return rollout.session_id
    except (OSError, ValueError):
        return None
    return None


def _capture_input_wait(record: SupervisorSession, probe: PaneProbe) -> str | None:
    if record.pane_id is None:
        return None
    try:
        screen = probe.capture(record.pane_id)
        if screen is not None and service.pane_matches(record, probe, probe.panes(), probe.boot_id()):
            return recognize_native_input_wait(record.provider, screen)
    except OSError:
        pass
    return None


async def _reconcile_record(
    db: AsyncSession, record: SupervisorSession, *, probe: PaneProbe, now: datetime,
    actor: dict, spawner: service.Spawner,
) -> str | None:
    if record.state in ("running", "stopping"):
        owner = await db.get(FactoryUser, record.owner_user_id, populate_existing=True)
        if owner is not None and owner.removed_at is not None:
            await service.stop_removed_record(db, record, actor, probe=probe, spawner=spawner)
            return record.state

    if record.state == "stopping":
        if (record.end_reason != "stop_waiting_for_pane" and record.boot_id
                and record.boot_id != await asyncio.to_thread(probe.boot_id)
                and service.session_name(record) not in await asyncio.to_thread(probe.panes)):
            await service.mark_lost(db, record, now, "pane_lost", actor)
            return "lost"
        try:
            await service.stop_record(db, record, actor, probe=probe, spawner=spawner, reason="reconcile_stop")
        except service.SupervisorSessionError as exc:
            if exc.code != "supervisor_identity_unproven":
                raise
        return record.state

    if record.state == "starting" and _utc(now) - _utc(record.created_at) <= _LAUNCH_TIMEOUT:
        return None

    panes = await asyncio.to_thread(probe.panes)
    name = service.session_name(record)
    if record.state == "lost":
        if record.end_reason == _ORPHAN_PANE and name not in panes:
            record.ended_at = now
            await service.audit_lifecycle(db, record, "orphan_released", actor, _ORPHAN_PANE)
            await operations_health_service.resolve_supervisor_orphan_finding(db, session_id=record.id, now=now)
            return "released"
        return None
    if record.state == "starting":
        if name in panes:
            # Keep the unique reservation until a subsequent observation confirms exit.
            await service.mark_lost(db, record, now, _ORPHAN_PANE, actor, hold_reservation=True)
            await operations_health_service.record_supervisor_session_finding(
                db, session_id=record.id, scope_id=record.scope_id, code=_ORPHAN_PANE,
            )
            return "lost"
        record.state = "failed"
        record.ended_at = now
        record.end_reason = "launch_incomplete"
        await service.audit_lifecycle(db, record, "launch_incomplete", actor, record.end_reason)
        return "failed"

    boot = await asyncio.to_thread(probe.boot_id)
    if not await asyncio.to_thread(service.pane_matches, record, probe, panes, boot):
        await service.mark_lost(db, record, now, "pane_lost", actor)
        return "lost"
    record.verified_at = now
    waiting = await asyncio.to_thread(_capture_input_wait, record, probe)
    # An unavailable or unrecognised capture is still unknown. It cannot
    # substantiate a current wait, just as a recognised clear screen cannot.
    if waiting is None or waiting == "clear":
        record.waiting_input_reason = None
        record.waiting_input_since = None
    elif waiting != record.waiting_input_reason or record.waiting_input_since is None:
        record.waiting_input_reason = waiting
        record.waiting_input_since = now
    if record.provider == "codex-cli" and record.harness_session_id is None:
        record.harness_session_id = await asyncio.to_thread(_capture_codex_id, record, probe, now)
    return "verified"


async def reconcile_all(
    db: AsyncSession, *, probe: PaneProbe, now: datetime, spawner: service.Spawner = spawn,
) -> dict[str, int]:
    now = _utc(now).replace(tzinfo=None)
    counts = dict.fromkeys(("verified", "lost", "failed", "stopping", "stopped", "released", "unavailable"), 0)
    active = ("running", "starting", "stopping", "lost")
    ids = (await db.scalars(select(SupervisorSession.id).where(
        SupervisorSession.ended_at.is_(None), SupervisorSession.state.in_(active),
    ).order_by(SupervisorSession.id))).all()
    await db.commit()
    actor = audit.derive_actor(actor_kind="system")
    for session_id in ids:
        status = None
        await serialize_policy_write(db)
        record = await db.get(SupervisorSession, session_id, populate_existing=True)
        if record is not None and record.ended_at is None and record.state in active:
            try:
                status = await _reconcile_record(db, record, probe=probe, now=now, actor=actor, spawner=spawner)
            except OSError:
                status = "unavailable"
            if status is not None:
                counts[status] += 1
        await db.commit()
        if status in {"lost", "stopped"}:
            try:
                await pane_hub.close_lost_hub(session_id)
            except OSError as exc:
                logger.warning("Supervisor pane hub cleanup failed (%s)", type(exc).__name__)
    return counts


@asynccontextmanager
async def reconcile_supervisor_sessions(session_factory):
    probe = PaneProbe()

    try:
        result = load_layout()
        if not result.errors:
            async with session_factory() as db:
                running = (await db.scalars(select(SupervisorSession).where(
                    SupervisorSession.state == "running", SupervisorSession.ended_at.is_(None),
                ))).all()
                await db.commit()
            if running:
                panes = await asyncio.to_thread(probe.panes)
                running = [record for record in running if (record.pane_id, record.pane_pid)
                           in panes.get(service.session_name(record), ())]
            await pane_hub.cleanup_startup(result.layout, running, probe=probe)
    except Exception as exc:
        logger.warning("Supervisor pane stream startup cleanup failed (%s)", type(exc).__name__)

    try:
        async with session_factory.begin() as db:
            await forget_cached_summaries(db)
    except Exception as exc:
        logger.warning("Supervisor session cache clean-up failed (%s)", type(exc).__name__)

    async def tick() -> None:
        try:
            async with session_factory() as db:
                await reconcile_all(db, probe=probe, now=datetime.now(timezone.utc))
        except Exception as exc:
            logger.warning("Supervisor session reconciliation failed (%s)", type(exc).__name__)
        try:
            async with session_factory.begin() as db:
                await serialize_policy_write(db)
                await lock_registered_actor(db)
                await sync_factory_supervisor(db, recording_actor=audit.derive_actor(actor_kind="system"))
        except Exception as exc:
            logger.warning("Factory Supervisor reconciliation failed (%s)", type(exc).__name__)

    async def repeat() -> None:
        while True:
            await asyncio.sleep(30)
            await tick()
            loop_progress.completed("supervisor-reconcile")

    await tick()
    loop_progress.completed("supervisor-reconcile")
    task = asyncio.create_task(repeat())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
