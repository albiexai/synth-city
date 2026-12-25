"""Ownership rules for external actors used as Supervisors."""

from datetime import datetime
from typing import Literal

from sqlalchemy import and_, distinct, exists, func, or_, select, update

from app.models.database import AgentTeamPreset, FactoryUser, MailExternalActor, TeamDirector
from app.services import agent_team_supervisor_service as binding
from app.services import factory_audit_service as audit
from app.services.principal import Principal
from app.services.user_sessions import signin_enabled


class SupervisorOwnershipError(ValueError):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


async def check_bind_owner(db, actor_id: int, preset_id: int, principal: Principal) -> None:
    if principal.credential == "emergency_key" or not signin_enabled():
        return
    actor = await db.get(MailExternalActor, actor_id, populate_existing=True)
    if actor is None:
        raise SupervisorOwnershipError(404, "supervisor_actor_missing")
    if actor.owner_user_id is None:
        raise SupervisorOwnershipError(403, "supervisor_actor_unowned")
    if not await is_active_team_director(db, preset_id, actor.owner_user_id):
        raise SupervisorOwnershipError(403, "supervisor_owner_not_team_director")


async def is_active_team_director(db, preset_id: int, user_id: int) -> bool:
    director = await db.scalar(select(TeamDirector.user_id).join(FactoryUser, FactoryUser.id == TeamDirector.user_id).where(
        TeamDirector.preset_id == preset_id, TeamDirector.user_id == user_id, FactoryUser.removed_at.is_(None),
    ))
    return director is not None


async def is_active_admin(db, user_id: int) -> bool:
    admin = await db.scalar(select(FactoryUser.id).where(
        FactoryUser.id == user_id, FactoryUser.role == "admin", FactoryUser.removed_at.is_(None),
    ))
    return admin is not None


def acting_team():
    """The join of an actor to each team that it serves and that its active owner directs."""
    directed = select(TeamDirector.preset_id).join(FactoryUser, FactoryUser.id == TeamDirector.user_id).where(
        TeamDirector.user_id == MailExternalActor.owner_user_id, FactoryUser.removed_at.is_(None),
    ).correlate(MailExternalActor)
    return and_(AgentTeamPreset.supervisor_actor_id == MailExternalActor.id, AgentTeamPreset.id.in_(directed))


async def teams_acting(db, actor_id: int) -> set[int] | None:
    """Return the acting scope for an owned actor, or the legacy policy sentinel."""
    rows = (await db.execute(select(MailExternalActor.owner_user_id, AgentTeamPreset.id.label("team_id"))
        .select_from(MailExternalActor).outerjoin(AgentTeamPreset, acting_team())
        .where(MailExternalActor.id == actor_id))).all()
    if not rows or rows[0].owner_user_id is None:
        return None
    return {row.team_id for row in rows if row.team_id is not None}


async def owned_actor_allows_team(db, actor_id: int, preset_id: int) -> bool:
    teams = await teams_acting(db, actor_id)
    return teams is None or preset_id in teams


async def lock_owned_actor(db, actor_id: int) -> None:
    """Fence owned-actor writes against policy changes that lock the same actor."""
    await db.execute(update(MailExternalActor).where(
        MailExternalActor.id == actor_id, MailExternalActor.owner_user_id.is_not(None),
    ).values(was_bound_as_supervisor=MailExternalActor.was_bound_as_supervisor)
      .execution_options(synchronize_session=False))


def unowned_supervisors():
    actor = MailExternalActor
    bound = exists().where(AgentTeamPreset.supervisor_actor_id == actor.id).correlate(actor)
    return and_(actor.owner_user_id.is_(None), actor.browser_user_id.is_(None), actor.browser_admission.is_(None),
                or_(actor.was_bound_as_supervisor, bound))


async def _assignment_refusal(db, actor, user_id: int) -> str | None:
    if actor.browser_user_id is not None or actor.browser_admission is not None:
        return "browser_actor_not_assignable"
    if actor.owner_user_id is not None and actor.owner_user_id != user_id:
        return "actor_owned_by_other_user"
    directs = exists().where(TeamDirector.preset_id == AgentTeamPreset.id, TeamDirector.user_id == user_id)
    other_team = await db.scalar(select(AgentTeamPreset.id).where(
        AgentTeamPreset.supervisor_actor_id == actor.id, ~directs,
    ).limit(1))
    if other_team is not None:
        return "actor_bound_to_other_users_team"
    return None


async def assign_owner(db, actor_id: int, user_id: int, *, principal: Principal) -> None:
    from app.services.team_directors_service import serialize_policy_write

    await serialize_policy_write(db)
    if principal.credential == "session" and not await is_active_admin(db, principal.user_id):
        raise SupervisorOwnershipError(403, "admin_required")
    owner = await db.scalar(select(FactoryUser.id).where(FactoryUser.id == user_id, FactoryUser.removed_at.is_(None)))
    if owner is None:
        raise SupervisorOwnershipError(404, "User not found")
    actor = await db.get(MailExternalActor, actor_id, populate_existing=True, with_for_update=True)
    if actor is None:
        raise SupervisorOwnershipError(404, "supervisor_actor_missing")
    refusal = await _assignment_refusal(db, actor, user_id)
    if refusal is not None:
        raise SupervisorOwnershipError(409, refusal)
    if actor.owner_user_id == user_id:
        return
    actor.owner_user_id = user_id
    await audit.record_event(db, event_kind="policy_change", source="supervisor_ownership.assignment",
        occurred_at=datetime.utcnow(), actor=audit.derive_actor(actor_kind="operator"),
        before_values={"supervisor_actor_id": actor_id, "owner_user_id": None},
        after_values={"supervisor_actor_id": actor_id, "owner_user_id": user_id},
        sanitized_reason="supervisor_owner_assigned")


async def assign_owners_on_upgrade(conn) -> dict[str, int]:
    """Claim the migration stamp and assign eligible actors in the same transaction."""
    from app.database import record_compat_migration

    if not await record_compat_migration(conn, "v46_supervisor_owner_assignment", if_absent=True):
        return {"assigned": 0}

    user_ids = (await conn.scalars(select(FactoryUser.id).where(FactoryUser.removed_at.is_(None)).limit(2))).all()
    actor = MailExternalActor
    if len(user_ids) == 1:
        statement = update(actor).where(unowned_supervisors()).values(owner_user_id=user_ids[0])
    else:
        active = select(TeamDirector.preset_id, TeamDirector.user_id).join(
            FactoryUser, FactoryUser.id == TeamDirector.user_id,
        ).where(FactoryUser.removed_at.is_(None)).subquery()
        candidates = select(actor.id.label("actor_id"), func.min(active.c.user_id).label("owner_user_id")).join(
            AgentTeamPreset, AgentTeamPreset.supervisor_actor_id == actor.id,
        ).outerjoin(active, active.c.preset_id == AgentTeamPreset.id).where(unowned_supervisors()).group_by(
            actor.id,
        ).having(
            func.count(distinct(active.c.user_id)) == 1, func.count(active.c.user_id) == func.count(),
        ).subquery()
        statement = update(actor).where(actor.id == candidates.c.actor_id).values(owner_user_id=candidates.c.owner_user_id)
    result = await conn.execute(statement)
    return {"assigned": result.rowcount}


async def unbind_teams_no_longer_directed(
    db, user_id: int, *, reason: Literal["director_removed", "user_removed"], recording_actor: dict,
) -> list[int]:
    """Clear the affected bindings within the locked Director or user transaction."""
    from app.services.team_directors_service import UserPolicyError

    directs = exists().where(TeamDirector.preset_id == AgentTeamPreset.id, TeamDirector.user_id == user_id)
    affected = select(AgentTeamPreset.id).join(
        MailExternalActor, MailExternalActor.id == AgentTeamPreset.supervisor_actor_id,
    ).where(MailExternalActor.owner_user_id == user_id, ~directs)
    preset_ids = (await db.scalars(affected.order_by(AgentTeamPreset.id))).all()
    unbound = []
    for preset_id in preset_ids:
        for attempt in range(3):
            if attempt and await db.scalar(affected.where(AgentTeamPreset.id == preset_id)) is None:
                break
            try:
                await binding.apply_binding(db, preset_id, actor_id=None, grace_seconds=None, set_grace=False,
                                            recording_actor=recording_actor, reason=reason)
            except ValueError as exc:
                if str(exc) != "supervisor_binding_changed":
                    raise
            else:
                unbound.append(preset_id)
                break
        else:
            raise UserPolicyError(409, "supervisor_binding_changed")
    return unbound
