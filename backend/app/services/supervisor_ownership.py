"""Ownership rules for external actors used as Supervisors."""

from sqlalchemy import select

from app.models.database import FactoryUser, MailExternalActor, TeamDirector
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
    director = await db.scalar(select(TeamDirector.user_id).join(FactoryUser, FactoryUser.id == TeamDirector.user_id).where(
        TeamDirector.preset_id == preset_id, TeamDirector.user_id == actor.owner_user_id,
        FactoryUser.removed_at.is_(None),
    ))
    if director is None:
        raise SupervisorOwnershipError(403, "supervisor_owner_not_team_director")
