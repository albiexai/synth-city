"""#1488: API-equivalent campaign cost over the recorded current sessions."""
from __future__ import annotations

import asyncio
import pwd
import re
from dataclasses import dataclass, replace
from datetime import date, datetime
from math import fsum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.database import AgentTeamSlot, Campaign, MailAgentSession
from app.services import agent_activity_service as activity
from app.services.claude_activity_service import _identity as claude_identity
from app.services.claude_cost_reader import ClaudeMember, CostReport, MemberCost, ModelUsage, read_claude_usage
from app.services.codex_cost_reader import CodexMember, read_codex_usage
from app.services.codex_process_identity import explicit_resume, plain_start
from app.services.factory_audit_service import current_context_key

READABLE_PROVIDERS = {"claude-code", "codex-cli"}
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}")


class HealthUnknownMember(BaseModel):
    member: str
    reason: str


class HealthCost(BaseModel):
    """The #1256 cost headline contract. A missing amount is unknown."""

    value_usd: float | None = None
    coverage: Literal["full", "partial", "unavailable"] = "unavailable"
    members_total: int | None = None
    members_known: int | None = None
    unknown_members: list[HealthUnknownMember] = []
    prices_as_of: str | None = None
    reasons: list[str] = []


class UnattributedCost(BaseModel):
    events: int | None
    value_usd: float | None
    reasons: list[str]


class HealthCostWithUnattributed(HealthCost):
    unattributed: UnattributedCost


class CampaignCostMember(BaseModel):
    slot_id: int
    member: str
    provider: str
    events: int | None = None
    models: list[ModelUsage] = []
    value_usd: float | None = None
    reasons: list[str] = []


class CampaignCost(HealthCost):
    members: list[CampaignCostMember] = []
    unattributed: UnattributedCost | None = None
    # #1565 audit K4: each member's usage is read from its current session only; true whenever a session was read,
    # even when no amount is known, so the page can say so. Additive: older payloads read back as false.
    current_session_only: bool = False


@dataclass(frozen=True)
class _RosterSlot:
    id: int
    name: str
    provider: str
    workspace: str | None
    session_id: str | None
    reason: str | None
    binding: activity.ActivityBinding | None


async def _roster(db: AsyncSession, preset_id: int) -> list[_RosterSlot]:
    slots = (await db.execute(select(AgentTeamSlot.id, AgentTeamSlot.display_name, AgentTeamSlot.provider)
                             .where(AgentTeamSlot.preset_id == preset_id)
                             .order_by(AgentTeamSlot.position, AgentTeamSlot.id))).all()
    # Keep the full configured roster. An unavailable binding makes a slot unknown, regardless of its enabled status.
    # Native activity supplies authenticated Mail bindings and records any duplicate native session ids.
    inputs = {entry[0]: entry[1:] for entry in await activity._team_inputs(db, preset_id)}
    roster = []
    for slot_id, name, provider in slots:
        bound_provider, session, bindings, duplicate = inputs.get(slot_id, (None, None, [], False))
        workspace = bindings[0].cwd if (provider == bound_provider and len(bindings) == 1
                                        and Path(bindings[0].cwd).is_absolute()) else None
        reason = None
        if provider not in READABLE_PROVIDERS:
            reason = "harness_not_read"
        elif workspace is None or not session:
            reason = "binding_unverified"
        elif duplicate:
            reason = "competing_binding"
        roster.append(_RosterSlot(slot_id, name, provider, workspace, session if reason is None else None,
                                  reason, bindings[0] if workspace is not None else None))
    return roster


def _verify_session(slot: _RosterSlot, home: Path, uid: int) -> _RosterSlot:
    """A saved resume option by itself cannot tie a transcript to a live pane."""
    binding, session = slot.binding, slot.session_id
    if binding is None or session is None:
        return slot
    pid = binding.pane_pid
    process = activity._PROC / str(pid)
    reason = "binding_unverified"
    try:
        _, started = activity._process(pid)
        if started == binding.pane_start and process.stat().st_uid == uid:
            if slot.provider == "claude-code":
                matches = claude_identity(pid, session)
            else:
                argv = (process / "cmdline").read_bytes().split(b"\0")
                matches = explicit_resume(argv, session) or (plain_start(argv) and
                          activity._process_rollout_path(pid, home / ".codex", session) is not None)
            if activity._process(pid)[1] == started:
                if matches:
                    return slot
                reason = "session_mismatch"
    except (OSError, ValueError, IndexError):
        pass
    return replace(slot, session_id=None, reason=reason)


def _public_reason(reason: str) -> str:
    prefix, _, model = reason.partition(":")
    if prefix == "price_unknown" and not _MODEL_ID.fullmatch(model):
        return "model_not_recorded"
    return reason


def _unattributed(reports: tuple[CostReport, CostReport], other_workspaces: list[str]) -> UnattributedCost | None:
    # A shared workspace does not establish which team incurred unbound usage.
    shared = []
    for path in other_workspaces:
        try:
            if Path(path).is_absolute():
                shared.append(Path(path).resolve())
        except (OSError, RuntimeError, ValueError):
            continue
    reasons: set[str] = set()
    verified = []
    for report in reports:
        reasons.update(folder.reason for folder in report.unlisted)
        for usage in report.unattributed:
            if not usage.models:  # includes unreadable or ambiguous workspace candidates
                reasons.update(usage.unknown_reasons)
                continue
            location = Path(usage.workspace)
            if any(location.is_relative_to(path) or path.is_relative_to(location) for path in shared):
                reasons.add("unattributed_workspace_shared")
            else:
                verified.append(usage)
                reasons.update(usage.unknown_reasons)
    if not verified and not reasons:
        return None
    priced = [model.cost_usd for usage in verified for model in usage.models if model.cost_usd is not None]
    return UnattributedCost(events=sum(usage.messages for usage in verified) if verified else None,
                            value_usd=fsum(priced) if priced else None,
                            reasons=sorted({_public_reason(reason) for reason in reasons}))


def _read(roster: list[_RosterSlot], other_workspaces: list[str], start: datetime, end: datetime,
          agent_name: str) -> CampaignCost:
    try:
        agent = pwd.getpwnam(agent_name) if agent_name else None
    except KeyError:
        agent = None
    members: dict[str, MemberCost] = {}
    prices: date | None = None
    unattributed = None
    reports: tuple[CostReport, ...] = ()
    if agent and any(slot.workspace is not None for slot in roster):
        home = Path(agent.pw_dir)
        roster = [_verify_session(slot, home, agent.pw_uid) for slot in roster]
        bound = [(slot, slot.workspace) for slot in roster if slot.workspace is not None]
        claude = read_claude_usage(start, end, [
            ClaudeMember(str(slot.id), workspace, slot.session_id, slot.provider) for slot, workspace in bound
        ], home=home, uid=agent.pw_uid)
        codex = read_codex_usage(start, end, [
            CodexMember(str(slot.id), workspace, slot.session_id, slot.provider) for slot, workspace in bound
        ], codex_home=home / ".codex", uid=agent.pw_uid)
        members = {row.member: row for row in claude.members if row.unknown_reasons != ["harness_not_read"]}
        members.update((row.member, row) for row in codex.members if row.unknown_reasons != ["harness_not_read"])
        prices = claude.prices_as_of
        reports = (claude, codex)
        unattributed = _unattributed(reports, other_workspaces)

    rows = []
    for slot in roster:
        reason = slot.reason or ("agent_user_unavailable" if agent is None else None)
        member = members.get(str(slot.id)) if reason is None else None
        rows.append(CampaignCostMember(
            slot_id=slot.id, member=slot.name, provider=slot.provider,
            events=member.messages if member and (member.models or member.cost_usd is not None) else None,
            models=[model if _MODEL_ID.fullmatch(model.model) else replace(model, model="unrecorded")
                    for model in member.models] if member else [],
            value_usd=member.cost_usd if member else None,
            reasons=sorted({_public_reason(reason) for reason in member.unknown_reasons})
                    if member else [reason or "binding_unverified"],
        ))
    known = [row.value_usd for row in rows if row.value_usd is not None]
    unknown = [HealthUnknownMember(member=row.member, reason=row.reasons[0])
               for row in rows if row.value_usd is None]
    # Every attributed subtotal covers only the current session, even when every member has a priced record.
    reasons = ["current_session_only"] if known else sorted({reason for row in rows for reason in row.reasons})
    read = any(row.events is not None for row in rows)
    # #1565 audit K5: the price date only when a price was applied to a member's or unattributed usage
    priced = any(model.cost_usd is not None for report in reports for usage in [*report.members, *report.unattributed]
                 for model in usage.models)
    return CampaignCost(value_usd=fsum(known) if known else None, coverage="partial" if known else "unavailable",
                        members_known=len(known), members_total=len(rows), unknown_members=unknown,
                        prices_as_of=prices.isoformat() if prices and priced else None, reasons=reasons,
                        members=rows, unattributed=unattributed, current_session_only=read)


async def campaign_cost(db: AsyncSession, campaign: Campaign, start: datetime, end: datetime) -> CampaignCost:
    async def current() -> bool:
        return await current_context_key(db, "team", campaign.preset_id) == campaign.team_context_key

    if not await current():
        return CampaignCost(reasons=["team_retired"])
    roster = await _roster(db, campaign.preset_id)
    if not roster:
        return CampaignCost(members_total=0, members_known=0, reasons=["no_members"])
    foreign = select(AgentTeamSlot.repo_path).where(AgentTeamSlot.preset_id != campaign.preset_id).union(
        select(MailAgentSession.cwd).where(MailAgentSession.team_preset_id != campaign.preset_id,
                                           MailAgentSession.bound_pane_pid.is_not(None),
                                           MailAgentSession.cwd.is_not(None)))
    other_workspaces = [path for path in await db.scalars(foreign) if path is not None]
    agent = (settings.harness_agent_user or "").strip()
    result = await asyncio.to_thread(_read, roster, other_workspaces, start, end, agent)
    current_roster = await _roster(db, campaign.preset_id)
    if not await current():
        return CampaignCost(reasons=["team_retired"])
    if roster != current_roster:
        return CampaignCost(reasons=["binding_changed"])
    return result
