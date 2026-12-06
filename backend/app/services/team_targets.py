"""Resolve the resources named by a route to their current team."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated

from pydantic import Field, TypeAdapter, ValidationError
from sqlalchemy import BigInteger, bindparam, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.route_authority import TargetKind
from app.models.database import (
    AgentTeamPreset,
    AgentTeamSlot,
    AgentPaneBinding,
    Campaign,
    CampaignDesignFinding,
    CampaignDesignReview,
    FactoryContextKey,
    GithubWorkItem,
    GithubWorkspace,
    TeamGithubScope,
)
from app.utils import peer_process

# Match the route handlers' integer validation before applying the database ID bounds.
_ROUTE_ID = TypeAdapter(Annotated[int, Field(ge=1, le=2**63 - 1)])
_TARGET_ID = bindparam("target_id", type_=BigInteger)
_PRESET = select(AgentTeamPreset.id)
_SCOPE_TEAM = _PRESET.join(TeamGithubScope, TeamGithubScope.preset_id == AgentTeamPreset.id)
_CAMPAIGN_TEAM = (
    _PRESET.join(FactoryContextKey, FactoryContextKey.numeric_id == AgentTeamPreset.id)
    .join(Campaign, Campaign.team_context_key == FactoryContextKey.context_key)
    .where(FactoryContextKey.key_kind == "team", FactoryContextKey.retired_at.is_(None))
)
_TEAM_QUERIES = {
    "preset": _PRESET.where(AgentTeamPreset.id == _TARGET_ID),
    "scope": _SCOPE_TEAM.where(TeamGithubScope.id == _TARGET_ID),
    "work_item": _SCOPE_TEAM.join(GithubWorkItem, GithubWorkItem.scope_id == TeamGithubScope.id)
    .where(GithubWorkItem.id == _TARGET_ID),
    "workspace": _SCOPE_TEAM.join(GithubWorkspace, GithubWorkspace.scope_id == TeamGithubScope.id)
    .where(GithubWorkspace.id == _TARGET_ID),
    "slot": _PRESET.join(AgentTeamSlot, AgentTeamSlot.preset_id == AgentTeamPreset.id)
    .where(AgentTeamSlot.id == _TARGET_ID),
    "campaign": _CAMPAIGN_TEAM.where(Campaign.id == _TARGET_ID),
    "design_finding": _CAMPAIGN_TEAM
    .join(CampaignDesignReview, CampaignDesignReview.campaign_id == Campaign.id)
    .join(CampaignDesignFinding, CampaignDesignFinding.review_id == CampaignDesignReview.id)
    .where(CampaignDesignFinding.id == _TARGET_ID),
}


async def team_for(db: AsyncSession, kind: TargetKind, raw: str) -> int | None:
    """Look up a team using the target's live binding."""
    if kind == "pane":
        panes = await asyncio.to_thread(peer_process.list_tmux_panes)
        matches = {(pane.pane_id, pane.pid, pane.dead): pane for pane in panes if raw in (pane.target, pane.pane_id)}
        if len(matches) != 1:
            return None
        pane = next(iter(matches.values()))
        start = peer_process.live_tmux_pane_start(pane)
        return await _pane_team(db, pane.pid, start) if start is not None else None
    if kind == "pane_session":
        session = await bound_pane_session(db, raw)
        return session.team_id if session else None
    statement = _TEAM_QUERIES.get(kind)
    if statement is None:
        return None
    try:
        target_id = _ROUTE_ID.validate_python(raw)
    except ValidationError:
        return None
    return await db.scalar(statement, {"target_id": target_id})


async def _pane_team(db: AsyncSession, pid: int, start: str) -> int | None:
    return await db.scalar(
        _PRESET.join(AgentPaneBinding, AgentPaneBinding.preset_id == AgentTeamPreset.id)
        .where(AgentPaneBinding.pane_pid == pid, AgentPaneBinding.pane_proc_start == start)
    )


@dataclass(frozen=True)
class BoundPaneSession:
    session_id: str
    session_name: str
    team_id: int
    processes: frozenset[tuple[str, int, str]]


def _live_processes(panes: list[peer_process.TmuxPane]) -> frozenset[tuple[str, int, str]]:
    processes = set()
    for pane in panes:
        start = peer_process.live_tmux_pane_start(pane)
        if start is None:
            return frozenset()
        processes.add((pane.pane_id, pane.pid, start))
    return frozenset(processes)


async def bound_pane_session(db: AsyncSession, raw: str) -> BoundPaneSession | None:
    """Verify that every pane of one exact session belongs to the same team."""
    inventory = await asyncio.to_thread(peer_process.list_tmux_panes)
    matches = {pane.session_id for pane in inventory if raw in (
        pane.session_id, pane.session_name, pane.target, pane.pane_id,
    )}
    if len(matches) != 1:
        return None
    session_id = matches.pop()
    panes = [pane for pane in inventory if pane.session_id == session_id]
    processes = _live_processes(panes)
    if not processes:
        return None
    teams = {await _pane_team(db, pid, start) for _, pid, start in processes}
    if len(teams) != 1 or None in teams:
        return None
    team_id = teams.pop()
    assert team_id is not None
    return BoundPaneSession(session_id, panes[0].session_name, team_id, processes)


def pane_session_is_current(session: BoundPaneSession) -> bool:
    panes = [pane for pane in peer_process.list_tmux_panes()
             if pane.session_id == session.session_id and pane.session_name == session.session_name]
    return _live_processes(panes) == session.processes


async def team_for_route(
    db: AsyncSession, targets: tuple[tuple[TargetKind, str], ...], params: Mapping[str, str],
) -> int | None:
    """Return a team only when every declared target resolves to the same team."""
    teams = {await team_for(db, kind, params.get(parameter, "")) for kind, parameter in targets}
    if len(teams) == 1:
        return teams.pop()
    return None
