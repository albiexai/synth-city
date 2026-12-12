"""Scope checks: labels, auto merge requirements, Supervisor, first campaign and workspaces."""
from __future__ import annotations

import shlex

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import GithubWorkItem, TeamGithubScope
from app.models.schemas import DEFAULT_HEAD_VERIFIER_ROLES, ROLE_TRIM
from app.services.github_dispatch_service import _ineligible_owner
from app.services.installation.engine import CheckContext, Fix

from . import DATABASE_UNAVAILABLE, RECOMMENDED, MachineCheck, Reading, read_database
from .git_github import Scope, github_read, per_scope

FIRST_CAMPAIGN_DAILY_CAP = 10


async def _labels(ctx: CheckContext, item: Scope) -> tuple[set[str] | None, Reading | None]:
    labels, problem = await github_read(
        ctx, item, lambda client, _token: client.list_repo_labels(item.scope.repo_owner, item.scope.repo_name),
        operation="github.labels",
    )
    return (set(labels) if labels is not None else None), problem


async def _ready_label(ctx: CheckContext) -> list[Reading]:
    async def judge(item: Scope) -> Reading:
        labels, problem = await _labels(ctx, item)
        if problem is not None:
            return problem
        label = item.scope.dispatch_label
        if label not in labels:
            command = f"gh label create {shlex.quote(label)} -R {shlex.quote(item.repository)}"
            return Reading("fail", "The ready label does not exist on GitHub", {"label": label},
                           Fix(kind="command", text=command), item.subject)
        return Reading("pass", "The ready label exists", {"label": label}, subject=item.subject)
    return await per_scope(ctx, judge)


async def _lane_labels(ctx: CheckContext) -> list[Reading]:
    async def judge(item: Scope) -> Reading:
        # The builders dispatch may route to (#1064), keyed by slot so equal display names stay distinct.
        lanes = {slot.id: [str(label) for label in slot.area_labels or []] for slot in item.slots
                 if not _ineligible_owner(slot, item.preset.leader_slot_id)}
        if not any(lanes.values()):
            return Reading("pass", "No builder has lane labels", subject=item.subject)
        labels, problem = await _labels(ctx, item)
        if problem is not None:
            return problem
        unmatched = [f"slot {slot_id}: {', '.join(wanted)}" for slot_id, wanted in sorted(lanes.items())
                     if wanted and not labels.intersection(wanted)]
        if unmatched:
            return Reading("fail", "A member's lane labels match no label in the repository",
                           {"unmatched": "; ".join(unmatched)},
                           Fix(kind="info", text="Create the lane labels on GitHub, or change the members' lanes."),
                           item.subject)
        return Reading("pass", "Every member's lane labels exist", subject=item.subject)
    return await per_scope(ctx, judge)


async def _auto_merge_requirements(ctx: CheckContext) -> list[Reading]:
    from app.services.factory_delivery_policy import scope_policy

    async def judge(item: Scope) -> Reading:
        if item.scope.merge_policy != "auto":
            return Reading("pass", "Auto merge is off", subject=item.subject)
        # Head acceptance's selection: the configured roles replace the default, and the Leader never verifies.
        configured = item.scope.verifier_roles
        roles = set(DEFAULT_HEAD_VERIFIER_ROLES if configured is None else configured)
        missing = []
        if not any((slot.role or "").strip(ROLE_TRIM).lower() in roles and slot.id != item.preset.leader_slot_id
                   for slot in item.slots):
            missing.append("an enabled verifier")
        if not scope_policy(item.scope).required_checks:
            missing.append("required checks")
        if missing:
            return Reading("fail", "Auto merge is on without " + " and ".join(missing), {"missing": ", ".join(missing)},
                           Fix(kind="info", text="Enable a verifier and set the required checks, or turn auto merge "
                                                 "off."), item.subject)
        return Reading("pass", "Auto merge has a verifier and required checks", subject=item.subject)
    return await per_scope(ctx, judge)


async def _supervisor_bound(ctx: CheckContext) -> list[Reading]:
    async def judge(item: Scope) -> Reading:
        if item.preset.autonomy_enabled and item.preset.supervisor_actor_id is None:
            return Reading("warn", "No Supervisor is bound to a team with autonomy on",
                           fix=Fix(kind="info", text="Bind a Supervisor to the team on the Teams page."),
                           subject=item.subject)
        return Reading("pass", "A Supervisor is bound, or autonomy is off", subject=item.subject)
    return await per_scope(ctx, judge)


async def _first_campaign_caution(ctx: CheckContext) -> list[Reading]:
    async def merged_scopes(session: AsyncSession) -> set[int]:
        return set((await session.scalars(select(GithubWorkItem.scope_id).where(
            GithubWorkItem.dispatch_status == "merged").distinct())).all())

    merged = await read_database(ctx, merged_scopes)
    if merged is None:
        return [Reading("unknown", DATABASE_UNAVAILABLE)]

    async def judge(item: Scope) -> Reading:
        scope = item.scope
        risky = scope.merge_policy == "auto" or scope.max_auto_merges_per_day > FIRST_CAMPAIGN_DAILY_CAP
        if risky and scope.id not in merged:
            return Reading("warn", "Auto merge or a high daily cap on the team's first campaign",
                           {"merge_policy": scope.merge_policy, "max_auto_merges_per_day":
                            str(scope.max_auto_merges_per_day)},
                           Fix(kind="info", text="Start with human merges and a daily cap of 10 or less."),
                           item.subject)
        return Reading("pass", "No first-campaign merge risk", subject=item.subject)
    return await per_scope(ctx, judge)


async def _usable_workspace(ctx: CheckContext) -> list[Reading]:
    from app.services.github_workspace_readiness import read_workspace_readiness

    async def states(session: AsyncSession) -> dict[int, list[tuple[str, str | None]]]:
        scopes = (await session.scalars(select(TeamGithubScope).where(TeamGithubScope.enabled.is_(True)))).all()
        return {scope.id: [(row.state, row.reason) for row in (await read_workspace_readiness(session, scope)).workspaces]
                for scope in scopes}

    readiness = await read_database(ctx, states)
    if readiness is None:
        return [Reading("unknown", DATABASE_UNAVAILABLE)]

    async def judge(item: Scope) -> Reading:
        rows = readiness.get(item.scope.id, [])
        usable = sum(state in ("free", "leased") for state, _reason in rows)
        if not usable:
            reasons = sorted({reason for _state, reason in rows if reason}) or ["no_workspace"]
            return Reading("fail", "The scope has no usable dispatch workspace", {"reasons": ", ".join(reasons)},
                           Fix(kind="action", action_id="refresh_checks",
                               text="Add or repair a dispatch workspace for the scope, then refresh installation checks."),
                           item.subject)
        return Reading("pass", "The scope has a usable dispatch workspace", {"usable": str(usable)},
                       subject=item.subject)
    return await per_scope(ctx, judge)


CHECKS = (
    MachineCheck("scope.ready_label", _ready_label),
    MachineCheck("scope.lane_labels", _lane_labels),
    MachineCheck("scope.auto_merge_requirements", _auto_merge_requirements),
    MachineCheck("scope.supervisor_bound", _supervisor_bound, required_modes=RECOMMENDED),
    MachineCheck("scope.first_campaign_caution", _first_campaign_caution, required_modes=RECOMMENDED),
    MachineCheck("scope.usable_workspace", _usable_workspace),
)
