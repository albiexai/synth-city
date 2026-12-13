"""Team checks for presets with autonomy on: workspaces, registered members and the Supervisor check-in."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import AgentTeamPreset, AgentTeamSlot, MailTeamMember
from app.services.installation.engine import CheckContext, Fix

from . import DATABASE_UNAVAILABLE, RECOMMENDED, MachineCheck, Reading, read_database


@dataclass(frozen=True)
class Team:
    preset: AgentTeamPreset
    slots: tuple[AgentTeamSlot, ...]
    registered_slot_ids: frozenset[int]


async def _load_teams(session: AsyncSession) -> list[Team]:
    presets = (await session.scalars(
        select(AgentTeamPreset).where(AgentTeamPreset.autonomy_enabled.is_(True)).order_by(AgentTeamPreset.id),
    )).all()
    teams = []
    for preset in presets:
        slots = tuple((await session.scalars(select(AgentTeamSlot).where(
            AgentTeamSlot.preset_id == preset.id, AgentTeamSlot.enabled.is_(True),
        ).order_by(AgentTeamSlot.position))).all())
        registered = frozenset((await session.scalars(select(MailTeamMember.team_slot_id).where(
            MailTeamMember.team_preset_id == preset.id, MailTeamMember.team_slot_id.is_not(None),
        ))).all())
        teams.append(Team(preset, slots, registered))
    return teams


async def _per_team(ctx: CheckContext, judge) -> list[Reading]:
    teams = await read_database(ctx, _load_teams)
    if teams is None:
        return [Reading("unknown", DATABASE_UNAVAILABLE)]
    return [await judge(team) for team in teams]


def _subject(team: Team) -> str:
    return f"preset:{team.preset.id}"


async def _workspaces(ctx: CheckContext) -> list[Reading]:
    async def judge(team: Team) -> Reading:
        exists = await asyncio.gather(*(asyncio.to_thread(Path(slot.repo_path).is_dir) for slot in team.slots))
        missing = [slot.display_name for slot, found in zip(team.slots, exists, strict=True) if not found]
        untrusted = [slot.display_name for slot in team.slots if slot.workspace_trust_status == "failed"]
        if missing or untrusted:
            evidence = {key: ", ".join(names) for key, names in (("missing", missing), ("trust_failed", untrusted))
                        if names}
            return Reading("fail", "A member workspace is missing or untrusted", evidence,
                           Fix(kind="info", text="Recreate or re-trust the listed member workspaces on the Teams page."),
                           _subject(team))
        return Reading("pass", "Every enabled member has a workspace", {"members": str(len(team.slots))},
                       subject=_subject(team))
    return await _per_team(ctx, judge)


async def _members_registered(ctx: CheckContext) -> list[Reading]:
    async def judge(team: Team) -> Reading:
        missing = [slot.display_name for slot in team.slots if slot.id not in team.registered_slot_ids]
        if missing:
            return Reading("fail", "An enabled member is not registered in Agent Mail", {"missing": ", ".join(missing)},
                           Fix(kind="info", text="Teams → the team → re-register the listed members."),
                           _subject(team))
        return Reading("pass", "Every enabled member is registered in Agent Mail", subject=_subject(team))
    return await _per_team(ctx, judge)


async def _supervisor_checkin(ctx: CheckContext) -> list[Reading]:
    from app.services.agent_team_supervisor_service import supervisor_observation

    async def judge(team: Team) -> Reading:
        observed = supervisor_observation(team.preset, now=ctx.now)
        status = observed["status"]
        if status == "healthy":
            return Reading("pass", "The Supervisor checked in on time", subject=_subject(team))
        if status == "none":
            return Reading("warn", "No Supervisor is bound to this team", {"status": status},
                           Fix(kind="info", text="Bind a Supervisor to the team on the Teams page."), _subject(team))
        return Reading("warn", "The Supervisor has not checked in within its grace period", {"status": status},
                       Fix(kind="info", text="Check that the Supervisor is running and checking in."), _subject(team))
    return await _per_team(ctx, judge)


CHECKS = (
    MachineCheck("teams.workspaces", _workspaces),
    MachineCheck("teams.members_registered", _members_registered),
    MachineCheck("teams.supervisor_checkin", _supervisor_checkin, required_modes=RECOMMENDED),
)
