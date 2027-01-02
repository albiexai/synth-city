"""Resolve the fixed roster and scope settings, and hash the entire plan."""

import hashlib
import json
from typing import Literal

from .contracts import (
    Harness,
    PreflightFacts,
    RosterSlot,
    SetupModel,
    SetupRequest,
    TeamName,
)


class ScopePlan(SetupModel):
    merge_policy: Literal["human"] = "human"
    enabled: Literal[False] = False
    github_auth_mode: Literal["ambient"] = "ambient"
    max_approval_rounds: Literal[3] = 3
    max_concurrent_dispatched: Literal[1] = 1
    max_verification_retries: Literal[1] = 1
    max_auto_merges_per_day: Literal[0] = 0
    max_build_parallelism: Literal[1] = 1
    builds_out_of_tree: Literal[False] = False
    dispatch_label: str
    design_label: str


class SetupPlan(PreflightFacts):
    format_version: Literal[1] = 1
    team_name: TeamName
    harness: Harness
    roster: tuple[RosterSlot, ...]
    autonomy_enabled: Literal[False] = False
    scope: ScopePlan


def build_plan(request: SetupRequest, facts: PreflightFacts) -> SetupPlan:
    roster = (
        RosterSlot(display_name="Leader", role="Leader"),
        *(RosterSlot(display_name=f"Builder {number}", role="Worker") for number in range(1, request.builders + 1)),
        RosterSlot(display_name="Reviewer", role="verifier"),
    )
    return SetupPlan(
        **facts.model_dump(),
        team_name=request.team_name or facts.repo_name,
        harness=request.harness,
        roster=roster,
        scope=ScopePlan(dispatch_label=facts.dispatch_label.name, design_label=facts.design_label.name),
    )


def plan_hash(plan: SetupPlan) -> str:
    """The full SHA-256 of canonical JSON, with all fields and no omitted defaults."""
    canonical = json.dumps(plan.model_dump(mode="json"), sort_keys=True, ensure_ascii=False,
                           separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
