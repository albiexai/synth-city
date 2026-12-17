"""Resolve the resources named by a route to their current team."""

import asyncio
from collections.abc import Mapping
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
    MailTeamMember,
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
    "member": _PRESET.join(MailTeamMember, MailTeamMember.team_preset_id == AgentTeamPreset.id)
    .where(MailTeamMember.id == _TARGET_ID),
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


async def team_for_route(
    db: AsyncSession, targets: tuple[tuple[TargetKind, str], ...], params: Mapping[str, str],
) -> int | None:
    """Return a team only when every declared target resolves to the same team."""
    teams = {await team_for(db, kind, params.get(parameter, "")) for kind, parameter in targets}
    if len(teams) == 1:
        return teams.pop()
    return None
