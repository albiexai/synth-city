"""Register a factory Supervisor and project its coverage onto teams."""

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from sqlalchemy import and_, or_, select, update

from app.models.database import AgentTeamPreset, FactorySupervisorBinding, MailExternalActor, TeamDirector
from app.services import agent_team_supervisor_service as team_supervisor
from app.services import factory_audit_service as audit
from app.services.principal import Principal
from app.services.supervisor_ownership import is_active_admin
from app.services.team_directors_service import UserPolicyError, serialize_policy_write

logger = logging.getLogger(__name__)


def _registration_view(binding: FactorySupervisorBinding | None) -> dict:
    return {
        "actor_id": binding.actor_id if binding else None,
        "binding_version": binding.binding_version if binding else 0,
        "bound_at": binding.bound_at if binding else None,
        "bound_by_user_id": binding.bound_by_user_id if binding else None,
    }


async def read_factory_supervisor(db) -> dict:
    return _registration_view(await db.get(FactorySupervisorBinding, 1, populate_existing=True))


def _registered_actor():
    return select(MailExternalActor.id, MailExternalActor.owner_user_id).join(
        FactorySupervisorBinding, FactorySupervisorBinding.actor_id == MailExternalActor.id,
    ).where(FactorySupervisorBinding.id == 1)


async def lock_registered_actor(db) -> None:
    """Keep actor-before-team lock order when a policy write may add coverage."""
    await db.execute(_registered_actor().with_for_update(of=MailExternalActor))


async def _check_registration_actor(db, actor, principal: Principal) -> None:
    if actor is None:
        raise UserPolicyError(404, "supervisor_actor_missing")
    if actor.browser_user_id is not None or actor.browser_admission is not None:
        raise UserPolicyError(409, "browser_actor_not_assignable")
    owner_id = actor.owner_user_id
    if (owner_id is None or (principal.credential != "emergency_key" and owner_id != principal.user_id)
            or not await is_active_admin(db, owner_id)):
        raise UserPolicyError(403, "factory_supervisor_not_owned")


def _check_initial_registration_version(expected_binding_version: int) -> None:
    if expected_binding_version != 0:
        raise UserPolicyError(409, "factory_supervisor_binding_changed")


async def bind_factory_supervisor(db, *, actor_id: int | None, expected_binding_version: int,
                                  principal: Principal) -> dict:
    await serialize_policy_write(db)
    if principal.credential != "emergency_key" and not await is_active_admin(db, principal.user_id):
        raise UserPolicyError(403, "admin_required")
    binding = await db.get(FactorySupervisorBinding, 1, populate_existing=True)
    before = _registration_view(binding)
    if binding is None:
        _check_initial_registration_version(expected_binding_version)
    actor_ids = {value for value in (before["actor_id"], actor_id) if value is not None}
    if actor_ids:
        await db.execute(select(MailExternalActor.id).where(MailExternalActor.id.in_(actor_ids))
                         .order_by(MailExternalActor.id).with_for_update())
    actor = None
    if actor_id is not None:
        actor = await db.get(MailExternalActor, actor_id, populate_existing=True)
        await _check_registration_actor(db, actor, principal)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    after = {"actor_id": actor_id, "binding_version": expected_binding_version + 1,
             "bound_at": now if actor_id is not None else None,
             "bound_by_user_id": principal.user_id if actor_id is not None else None}
    if binding is None:
        db.add(FactorySupervisorBinding(id=1, **after))
    else:
        result = await db.execute(update(FactorySupervisorBinding).where(
            FactorySupervisorBinding.id == 1, FactorySupervisorBinding.binding_version == expected_binding_version,
        ).values(**after))
        if result.rowcount != 1:
            raise UserPolicyError(409, "factory_supervisor_binding_changed")
    if actor is not None:
        actor.was_bound_as_supervisor = True

    recording_actor = audit.derive_actor(actor_kind="operator", via=principal.via)
    await audit.record_event(
        db, event_kind="policy_change", source="factory_supervisor.registration", occurred_at=now,
        actor=recording_actor, sanitized_reason="factory_supervisor_registered" if actor_id is not None
        else "factory_supervisor_removed",
        before_values={"supervisor_actor_id": before["actor_id"]},
        after_values={"supervisor_actor_id": actor_id},
    )
    await sync_factory_supervisor(db, recording_actor=recording_actor)
    await db.commit()
    return after


async def sync_factory_supervisor(db, *, recording_actor: dict) -> dict[str, int]:
    """Refresh inherited bindings within the caller's policy transaction."""
    # Production sessions have autoflush disabled. Include pending policy mutations in these reads.
    await db.flush()
    registration = (await db.execute(_registered_actor())).one_or_none()
    directed = set()
    desired_actor = None
    if registration and registration.owner_user_id is not None and await is_active_admin(db, registration.owner_user_id):
        desired_actor = registration.id
        directed = set(await db.scalars(select(TeamDirector.preset_id).where(
            TeamDirector.user_id == registration.owner_user_id,
        )))
    inherited = AgentTeamPreset.supervisor_binding_source == "factory"
    uncovered = and_(AgentTeamPreset.supervisor_actor_id.is_(None),
                     AgentTeamPreset.supervisor_binding_source.is_(None), AgentTeamPreset.id.in_(directed))
    teams = await db.execute(select(
        AgentTeamPreset.id, AgentTeamPreset.supervisor_actor_id, AgentTeamPreset.supervisor_binding_source,
    ).where(or_(inherited, uncovered)).order_by(AgentTeamPreset.id))
    changes = {"bound": 0, "unbound": 0}
    for team in teams:
        target = desired_actor if team.id in directed else None
        source = "factory" if target is not None else None
        if (team.supervisor_actor_id, team.supervisor_binding_source) == (target, source):
            continue
        await team_supervisor.apply_binding(db, team.id, actor_id=target, grace_seconds=None, set_grace=False,
                                            source="factory", recording_actor=recording_actor,
                                            reason="factory_supervisor_sync")
        changes["bound" if target is not None else "unbound"] += 1
    return changes


@asynccontextmanager
async def reconcile_factory_supervisor(session_factory):
    async def reconcile():
        while True:
            await asyncio.sleep(60)
            try:
                async with session_factory.begin() as db:
                    await serialize_policy_write(db)
                    await lock_registered_actor(db)
                    await sync_factory_supervisor(db, recording_actor=audit.derive_actor(actor_kind="system"))
            except Exception as exc:
                logger.warning("Factory Supervisor reconciliation failed (%s)", type(exc).__name__)

    task = asyncio.create_task(reconcile())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
