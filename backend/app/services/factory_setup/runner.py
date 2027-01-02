"""Serialize setup acceptance and run only the approved durable steps."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import database
from app.models.database import FactoryAuditEvent
from app.services.factory_supervisor import read_factory_supervisor
from app.services.principal import Principal, current_principal
from app.services.supervisor_ownership import is_active_admin
from app.services.supervisor_sessions.service import SupervisorSessionError
from app.services.user_sessions import live_session_method

from .contracts import BindSupervisor, ExistingCheckout, SetupRequest
from .plan import SetupPlan, build_plan, plan_hash
from .preflight import (
    PROVENANCE_CONFLICT_REMEDY,
    Check,
    SupervisorResolver,
    check_checkout,
    inspect_setup,
    setup_layout_check,
)
from .prepare import SetupPrepareError, prepare_setup
from .supervisor import (
    SetupSupervisorError,
    bind_proposing_supervisor,
    resolve_first_supervisor,
    start_first_supervisor,
)
from .team import (
    SETUP_EVENT,
    STEP_ORDER,
    SetupTeamError,
    TeamStep,
    _require_admin,
    _verified_state,
    apply_team_step,
    lookup_provenance,
    record_setup_event,
)


class SetupRunError(ValueError):
    def __init__(self, code: str, status: int = 409):
        self.code, self.status = code, status
        super().__init__(code)


@dataclass(frozen=True)
class SetupPreview:
    status: str
    checks: dict[str, Check]
    deferred: tuple[str, ...]
    plan: SetupPlan | None = None
    plan_hash: str | None = None


async def require_admin_session(db: AsyncSession, identity: object) -> Principal:
    if (not isinstance(identity, Principal) or identity.credential != "session" or identity.role != "admin"
            or identity.session_id is None or identity.sign_in_method is None):
        raise SetupRunError("setup_admin_session_required", 403)
    method = await live_session_method(db, identity.session_id, identity.user_id)
    if method != identity.sign_in_method or not await is_active_admin(db, identity.user_id):
        raise SetupRunError("setup_admin_session_required", 403)
    return identity


async def _check_target(db: AsyncSession, plan: SetupPlan, setup_id: str | None = None) -> None:
    records = await lookup_provenance(db, owner_user_id=plan.owner_user_id, repository_id=plan.repository_id,
                                      team_name=plan.team_name, checkout_path=plan.checkout.path)
    if tuple(record for record in records if record.setup_id != setup_id) != plan.reused_records:
        raise SetupTeamError("setup_provenance_changed")
    if setup_id is not None:
        current = [record for record in records if record.setup_id == setup_id]
        if len(current) != 1 or current[0].step != "accepted" or current[0].plan_hash != plan_hash(plan):
            raise SetupTeamError("setup_provenance_changed")
    if (await read_factory_supervisor(db))["actor_id"] is not None:
        raise SetupTeamError("setup_factory_supervisor_present")
    await _verified_state(db, plan, plan.reused_records)


async def _check_prepared_checkout(plan: SetupPlan, prepared: ExistingCheckout) -> None:
    if setup_layout_check().status != "ready":
        raise SetupRunError("setup_dedicated_unsupported")
    checks, actual = await check_checkout(Path(plan.checkout.path), plan.repo_owner,
                                          plan.repo_name, plan.base_branch, plan.base_commit)
    if actual != prepared or any(check.status != "ready" for check in checks.values()):
        raise SetupRunError("setup_checkout_changed")


class SetupRunner:
    """One active setup in the controller. Durable audit events survive its restart."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.task: asyncio.Task | None = None
        self.active_id: str | None = None
        self.failures: dict[str, str] = {}

    async def preview(self, db: AsyncSession, request: SetupRequest, principal: Principal, *,
                      supervisor_resolver: SupervisorResolver | None = None) -> SetupPreview:
        await require_admin_session(db, principal)
        layout = setup_layout_check()
        if layout.status != "ready":
            raise SetupRunError(layout.code)
        checks: dict[str, Check] = {}
        deferred: tuple[str, ...] = ()
        try:
            result = await inspect_setup(
                db, request, owner_user_id=principal.user_id,
                provenance_lookup=partial(lookup_provenance, db),
                supervisor_resolver=supervisor_resolver or partial(resolve_first_supervisor, db),
            )
            checks, deferred = result.checks, result.deferred
            if result.status not in {"ready", "repairable"} or result.facts is None:
                return SetupPreview(result.status, result.checks, result.deferred)
            plan = build_plan(request, result.facts)
            await _check_target(db, plan)
        except SetupTeamError as exc:
            remedy = (PROVENANCE_CONFLICT_REMEDY if exc.code == "setup_provenance_conflict"
                      else "Review setup history and preview again.")
            return SetupPreview("blocked", checks | {"provenance": Check("blocked", exc.code, remedy)}, deferred)
        except Exception:  # noqa: BLE001 - an unknown check must block acceptance
            return SetupPreview("unknown", checks | {"preflight": Check("unknown", "setup_preflight_failed",
                                "Review setup checks and preview again.")}, deferred)
        return SetupPreview(result.status, result.checks, result.deferred, plan, plan_hash(plan))

    async def start(self, db: AsyncSession, request: SetupRequest, expected_hash: str, principal: Principal, *,
                    supervisor_resolver: SupervisorResolver | None = None,
                    before_accept: Callable[[SetupPlan], Awaitable[None]] | None = None) -> dict:
        await require_admin_session(db, principal)
        if self.lock.locked():
            raise SetupRunError("setup_busy")
        async with self.lock:
            if self.task is not None and not self.task.done():
                raise SetupRunError("setup_busy")
            preview = await self.preview(db, request, principal, supervisor_resolver=supervisor_resolver)
            if preview.plan is None:
                raise SetupRunError("setup_preflight_blocked")
            if expected_hash != preview.plan_hash:
                raise SetupRunError("setup_plan_changed")
            plan = preview.plan
            setup_id = str(uuid4())
            try:
                await _require_admin(db, plan, principal)
                await _check_target(db, plan)
                if setup_layout_check().status != "ready":
                    raise SetupRunError("setup_dedicated_unsupported")
                if before_accept is not None:
                    await before_accept(plan)
                await record_setup_event(db, plan, setup_id, "accepted", principal)
                await db.commit()
            except BaseException as exc:
                await db.rollback()
                if isinstance(exc, SetupTeamError):
                    raise SetupRunError(exc.code, 403 if exc.code == "setup_admin_session_required" else 409) from None
                if isinstance(exc, Exception) and not isinstance(exc, SetupRunError):
                    raise SetupRunError("setup_accept_failed") from None
                raise
            self.active_id = setup_id
            self.task = asyncio.create_task(self._run(plan, setup_id, principal))
            return {"setup_id": setup_id, "status": "running"}

    async def _run(self, plan: SetupPlan, setup_id: str, principal: Principal) -> None:
        token = current_principal.set(principal)
        try:
            async with database.AsyncSessionLocal() as db:
                await _require_admin(db, plan, principal)
                await _check_target(db, plan, setup_id)
                await db.rollback()
                prepared = await prepare_setup(plan)
                await record_setup_event(db, plan, setup_id, "prepare", principal)
                await db.commit()
                team_steps: tuple[TeamStep, ...] = ("team", "leader", "scope")
                for step in team_steps:
                    await _check_prepared_checkout(plan, prepared)
                    scope_step = await apply_team_step(db, plan, setup_id, principal, step)
                await _check_prepared_checkout(plan, prepared)
                execute = bind_proposing_supervisor if isinstance(plan.supervisor, BindSupervisor) else start_first_supervisor
                await execute(db, plan, principal, scope_step)
        except (SetupRunError, SetupPrepareError, SetupTeamError, SetupSupervisorError) as exc:
            self.failures[setup_id] = exc.code
        except SupervisorSessionError as exc:
            self.failures[setup_id] = ("setup_supervisor_uncertain" if exc.code == "supervisor_launch_unconfirmed"
                                       else "setup_supervisor_failed")
        except Exception:  # noqa: BLE001 - never disclose an arbitrary background failure
            self.failures[setup_id] = "setup_run_failed"
        finally:
            current_principal.reset(token)

    async def state(self, db: AsyncSession, setup_id: str, owner_user_id: int) -> dict:
        events = (await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == SETUP_EVENT, FactoryAuditEvent.source == SETUP_EVENT,
            FactoryAuditEvent.correlation_id == setup_id, FactoryAuditEvent.actor_user_id == owner_user_id,
            FactoryAuditEvent.actor_kind == "operator", FactoryAuditEvent.actor_credential.in_(("session", "local_signin")),
            FactoryAuditEvent.action_outcome == "applied",
        ).order_by(FactoryAuditEvent.id))).all()
        if not events:
            raise SetupRunError("setup_not_found", 404)
        snapshots = [event.context_snapshot or {} for event in events]
        steps = tuple(snapshot.get("setup_step") for snapshot in snapshots)
        digest = snapshots[0].get("setup_plan_hash")
        if (steps != STEP_ORDER[:len(steps)] or any(snapshot.get("setup_id") != setup_id
                or snapshot.get("setup_plan_hash") != digest or snapshot.get("setup_owner_user_id") != owner_user_id
                for snapshot in snapshots)):
            raise SetupRunError("setup_provenance_conflict")
        error = self.failures.get(setup_id)
        if steps == STEP_ORDER:
            status = "completed"
        elif self.active_id == setup_id and self.task is not None and not self.task.done():
            status = "running"
        elif error is not None:
            status = "failed"
        else:
            status = "interrupted"
        last = snapshots[-1]
        return {"setup_id": setup_id, "plan_hash": digest, "status": status, "completed_steps": steps,
                "last_step": steps[-1], "error_code": error, **{
                    key: last.get(f"setup_{key}") for key in ("team_id", "leader_slot_id", "scope_id", "actor_id")
                }}


setup_runner = SetupRunner()
