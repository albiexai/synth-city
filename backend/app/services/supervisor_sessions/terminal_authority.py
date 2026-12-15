"""Who may type into a Supervisor's pane, and who may watch it."""

from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import SupervisorSession, TeamDirector
from app.services.bridge_terminal_tokens import TerminalPrincipal, TicketPrincipal
from app.services.supervisor_ownership import teams_acting

TerminalRole = Literal["type", "watch"]


async def _directed_teams(db: AsyncSession, user_id: int) -> set[int]:
    return set((await db.scalars(select(TeamDirector.preset_id).where(TeamDirector.user_id == user_id))).all())


async def user_terminal_role(
    db: AsyncSession, user_id: int, role: str, session: SupervisorSession, *, directed: set[int] | None = None,
) -> TerminalRole | None:
    """The role of a signed-in, not removed user. The caller has already checked the user's sign-in."""
    if user_id == session.owner_user_id:
        return "type"
    if role == "admin":
        return "watch"
    served = await teams_acting(db, session.actor_id)
    # A Supervisor that serves no team is visible to its owner and admins only.
    if not served:
        return None
    if directed is None:
        directed = await _directed_teams(db, user_id)
    return "watch" if all(team in directed for team in served) else None


async def supervisor_terminal_role(
    db: AsyncSession, principal: TerminalPrincipal, session: SupervisorSession,
) -> TerminalRole | None:
    """``type`` for the owner and the emergency key, ``watch`` for admins and Directors of every served team."""
    if not isinstance(principal, TicketPrincipal):
        return None
    if principal.emergency_key:
        return "type"
    from app.services.access_revocation import _user_session

    row = await _user_session(db, principal)
    if row is None:
        return None
    return await user_terminal_role(db, principal.user_id, row.role, session)


async def visible_roles(
    db: AsyncSession, user_id: int, role: str, sessions: list[SupervisorSession],
) -> dict[int, TerminalRole]:
    """Each session the signed-in user may type into or watch, with that role."""
    directed = await _directed_teams(db, user_id)
    roles = {}
    for session in sessions:
        terminal_role = await user_terminal_role(db, user_id, role, session, directed=directed)
        if terminal_role is not None:
            roles[session.id] = terminal_role
    return roles
