"""Registry for the checks added by installation health tasks."""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.services.installation.engine import Check, CheckContext, CheckResult, Fix, Severity, State
    from app.services.installation.layout import Mode


EXPECTED_CHECK_IDS: frozenset[str] = frozenset({
    "git.safe_directory", "github.auth", "github.repo_fetchable", "github.base_branch", "github.ci_on_base",
    "github.agent_token_rights",
    "harness.binary", "harness.login", "harness.agent_mail", "harness.codex_login_expiry",
    "scope.ready_label", "scope.lane_labels", "scope.auto_merge_requirements", "scope.supervisor_bound",
    "scope.first_campaign_caution", "scope.usable_workspace",
    "teams.workspaces", "teams.members_registered", "teams.supervisor_checkin",
    "users.first_admin", "users.every_team_has_director", "signin.configured", "signin.allowlist",
})
ALL_MODES: frozenset[Mode] = frozenset({"quick_start", "dedicated"})
DEDICATED: frozenset[Mode] = frozenset({"dedicated"})
RECOMMENDED: frozenset[Mode] = frozenset()
_registry: dict[str, Check] = {}


def register(check: Check) -> Check:
    if check.id in _registry or check.id in EXPECTED_CHECK_IDS:
        raise ValueError(f"Duplicate installation check: {check.id}")
    _registry[check.id] = check
    return check


def registered_checks() -> tuple[Check, ...]:
    from . import git_github, harnesses, multi_user, scopes, teams

    return (
        *git_github.CHECKS, *harnesses.CHECKS, *scopes.CHECKS, *teams.CHECKS, *multi_user.CHECKS,
        *_registry.values(),
    )


@dataclass(frozen=True)
class Reading:
    state: State
    summary: str
    evidence: dict[str, str] = field(default_factory=dict)
    fix: Fix | None = None
    subject: str | None = None


@dataclass(frozen=True)
class MachineCheck:
    id: str
    probe: Callable[[CheckContext], Awaitable[Reading | Sequence[Reading]]]
    depends_on_fields: frozenset[str] = frozenset()
    modes: frozenset[Mode] = ALL_MODES
    required_modes: frozenset[Mode] = ALL_MODES

    @property
    def area(self) -> str:
        return self.id.split(".", 1)[0]

    def severity(self, ctx: CheckContext) -> Severity:
        return "required" if ctx.layout.layout.mode in self.required_modes else "recommended"

    async def run(self, ctx: CheckContext) -> list[CheckResult]:
        from app.services.installation.engine import CheckResult

        measured = await self.probe(ctx)
        if isinstance(measured, Reading):
            measured = (measured,)
        return [
            CheckResult(
                id=self.id, subject=row.subject, area=self.area, severity=self.severity(ctx),
                state=row.state, summary=row.summary, evidence=row.evidence, fix=row.fix, checked_at=ctx.now,
            )
            for row in measured
        ]


def _capture_command(argv: tuple[str, ...]) -> str | None:
    # Commands need routing configuration, not the controller's full environment.
    environment = {name: os.environ[name] for name in ("PATH", "TMUX", "TMUX_TMPDIR") if name in os.environ}
    environment.update(LC_ALL="C", PATH=environment.get("PATH", os.defpath))
    try:
        completed = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=3, env=environment,
        )
        return completed.stdout.decode("utf-8") if completed.returncode == 0 else None
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None


async def read_command(*argv: str) -> str | None:
    return await asyncio.to_thread(_capture_command, argv)


async def read_tmux(ctx: CheckContext, *argv: str) -> str | None:
    layout = ctx.layout.layout
    if layout.mode == "dedicated":
        binary = await asyncio.to_thread(shutil.which, "tmux")
        if binary is None or Path(binary) != layout.install_root / "bin/tmux":
            return None
        return await read_command(binary, *argv)
    return await read_command("tmux", *argv)


def effective_agent_user(ctx: CheckContext) -> str:
    return ctx.settings.harness_agent_user or ctx.layout.layout.agent_user


DATABASE_UNAVAILABLE = "The Synth City database is not available to this check"


async def read_database(ctx: CheckContext, read: Callable[[AsyncSession], Awaitable[object]]) -> object | None:
    """Run one read with the context's read-only session; ``None`` when the context has no database."""
    if ctx.session_factory is None:
        return None
    async with ctx.session_factory() as session:
        return await read(session)
