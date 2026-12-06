"""Health checks for factory users, Team Directors and sign-in."""
from __future__ import annotations

import asyncio

from sqlalchemy import func, select

from app.models.database import AgentTeamPreset, FactoryUser, TeamDirector
from app.services.installation.engine import CheckContext

from . import RECOMMENDED, MachineCheck, Reading


async def _not_available(ctx: CheckContext) -> Reading:
    return Reading("unknown", "available after multi-user step 1/2")


async def _first_admin(ctx: CheckContext) -> Reading:
    if ctx.session_factory is None:
        return await _not_available(ctx)

    statement = select(func.count()).select_from(FactoryUser).where(
        FactoryUser.is_bootstrap.is_(True),
        FactoryUser.removed_at.is_(None),
        FactoryUser.role == "admin",
    )
    async with asyncio.timeout(10), ctx.session_factory() as session:
        count = (await session.execute(statement)).scalar_one()

    if count == 1:
        return Reading("pass", "One active bootstrap admin exists")
    return Reading("fail", "Expected one active bootstrap admin", {"count": str(count)})


async def _every_team_has_director(ctx: CheckContext) -> Reading | list[Reading]:
    if ctx.session_factory is None:
        return await _not_available(ctx)

    director_exists = select(TeamDirector.preset_id).where(
        TeamDirector.preset_id == AgentTeamPreset.id,
    ).exists()
    statement = select(AgentTeamPreset.id, director_exists).order_by(AgentTeamPreset.id)
    async with asyncio.timeout(10), ctx.session_factory() as session:
        presets = (await session.execute(statement)).all()

    return [
        Reading("pass", "The team has a Director", subject=f"preset:{preset_id}") if has_director
        else Reading("fail", "The team has no Director", subject=f"preset:{preset_id}")
        for preset_id, has_director in presets
    ]


CHECKS = (
    MachineCheck("users.first_admin", _first_admin, required_modes=RECOMMENDED),
    MachineCheck("users.every_team_has_director", _every_team_has_director, required_modes=RECOMMENDED),
    MachineCheck("signin.configured", _not_available, required_modes=RECOMMENDED),
    MachineCheck("signin.allowlist", _not_available, required_modes=RECOMMENDED),
)
