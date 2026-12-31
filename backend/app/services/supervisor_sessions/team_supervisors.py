"""The Supervisor of each team, for the Supervisor page (#3675).

Every signed-in person already reads this state on the team page. The answer holds no credential, address or note.
"""
from datetime import datetime, timezone

from pydantic import BaseModel
from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import AgentTeamPreset, MailExternalActor, SupervisorSession
from app.services.agent_team_supervisor_service import supervisor_address, supervisor_observation


class TeamSupervisor(BaseModel):
    preset_id: int
    team_name: str
    supervisor_name: str
    is_default: bool
    external: bool
    status: str
    checked_at: datetime | None
    next_check_at: datetime | None
    taken: bool
    """A launch by this person for this team is refused: ``team_has_other_supervisor``."""


class TeamSupervisors(BaseModel):
    checked_at: datetime
    teams: list[TeamSupervisor]


async def read_team_supervisors(db: AsyncSession, user_id: int) -> TeamSupervisors:
    """One row for each team that has a Supervisor."""
    now = datetime.now(timezone.utc)
    of_actor = SupervisorSession.actor_id == MailExternalActor.id
    last_start = select(func.max(SupervisorSession.created_at)).where(of_actor).correlate(
        MailExternalActor).scalar_subquery()
    running = exists().where(of_actor, SupervisorSession.ended_at.is_(None)).correlate(MailExternalActor)
    rows = (await db.execute(
        select(AgentTeamPreset, MailExternalActor, last_start.label("last_start"), running.label("running"))
        .join(MailExternalActor, MailExternalActor.id == AgentTeamPreset.supervisor_actor_id)
        .order_by(AgentTeamPreset.name, AgentTeamPreset.id))).all()
    # External: the factory runs no session of it, and it never did or it has since checked in with its token.
    external = {actor.id for team, actor, started, live in rows if not live and (started is None or (
        team.supervisor_checkin_via == "token" and team.supervisor_checked_at is not None
        and team.supervisor_checked_at > started))}
    teams = []
    for team, actor, _, _ in rows:
        observation = supervisor_observation(team, now=now, actor=actor)
        # The launch reuses an actor of this person only when all of these hold.
        reusable = (actor.owner_user_id == user_id and actor.revoked_at is None
                    and actor.browser_user_id is None and actor.browser_admission is None)
        teams.append(TeamSupervisor(
            preset_id=team.id, team_name=team.name, supervisor_name=supervisor_address(actor)["display_name"],
            is_default=team.supervisor_binding_source == "factory", external=actor.id in external,
            status=observation["status"], checked_at=observation["checked_at"],
            next_check_at=observation["next_check_at"],
            taken=team.supervisor_binding_source == "team" and not reusable))
    return TeamSupervisors(checked_at=now, teams=teams)
