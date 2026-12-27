"""Registry for the checks added by installation health tasks."""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from app.services.supervisor_sessions.tmux import SUPERVISOR_SOCKET_OPTION

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.services.installation.engine import Check, CheckContext, CheckResult, Fix, Severity, State
    from app.services.installation.layout import Mode


EXPECTED_CHECK_IDS: frozenset[str] = frozenset({
    "layout.mode", "layout.users", "layout.work_root", "layout.tool_versions", "layout.agent_user_consistent",
    "permissions.agent_tmux_sudoers", "permissions.agent_config_helper",
    "permissions.tmux_socket_reachable", "permissions.ptrace",
    "services.units_active", "services.database_writable", "services.backup_age",
    "secrets.operator_key_file", "secrets.env_credentials",
    "resources.memory", "resources.disk", "network.loopback_only", "platform.wsl_systemd",
    "users.operator_key_present",
    "git.safe_directory", "github.auth", "github.repo_fetchable", "github.base_branch", "github.ci_on_base",
    "github.agent_token_rights",
    "harness.binary", "harness.login", "harness.agent_mail", "harness.codex_login_expiry",
    "scope.ready_label", "scope.lane_labels", "scope.auto_merge_requirements", "scope.supervisor_bound",
    "scope.first_campaign_caution", "scope.usable_workspace", "scope.workspace_group_write",
    "teams.workspaces", "teams.members_registered", "teams.supervisor_checkin",
    "users.first_admin", "users.every_team_has_director", "signin.configured", "signin.allowlist",
    "signin.local_not_public",
    "channels.slack", "channels.harness",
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
    from . import (
        channels, git_github, harnesses, layout_checks, local_signin, multi_user, permissions, platform_checks,
        resources, scopes, secrets_env, services, teams,
    )

    return (
        *layout_checks.CHECKS, *permissions.CHECKS, *services.CHECKS, *secrets_env.CHECKS,
        *resources.CHECKS, *platform_checks.CHECKS, *git_github.CHECKS, *harnesses.CHECKS, *scopes.CHECKS,
        *teams.CHECKS, *multi_user.CHECKS, *local_signin.CHECKS, *channels.CHECKS, *_registry.values(),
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
    # #2073 (H3): what an acknowledgement of this check's warning holds for; None uses the default (state and evidence).
    ack_fingerprint: Callable[[CheckResult], str] | None = None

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


def _run_command(argv: tuple[str, ...]) -> subprocess.CompletedProcess[bytes] | None:
    # Commands need routing configuration, not the controller's full environment.
    environment = {name: os.environ[name] for name in ("PATH", "TMUX", "TMUX_TMPDIR") if name in os.environ}
    environment.update(LC_ALL="C", PATH=environment.get("PATH", os.defpath))
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=3, env=environment)
    except (OSError, subprocess.SubprocessError):
        return None


def _capture_command(argv: tuple[str, ...]) -> str | None:
    completed = _run_command(argv)
    try:
        return completed.stdout.decode("utf-8") if completed is not None and completed.returncode == 0 else None
    except UnicodeError:
        return None


async def read_command(*argv: str) -> str | None:
    return await asyncio.to_thread(_capture_command, argv)


def _socket_path(value: str) -> bool:
    return Path(value).is_absolute() and not any(char in value for char in "\0\r\n;")


async def _configured_tmux(ctx: CheckContext) -> tuple[str, ...] | None:
    layout = ctx.layout.layout
    binary = await asyncio.to_thread(shutil.which, "tmux")
    if binary is None or not Path(binary).is_absolute():
        return None
    if layout.mode == "dedicated" and Path(binary) != layout.install_root / "bin/tmux":
        return None
    if layout.tmux_command[0] not in {"tmux", binary}:
        return None
    options = layout.tmux_command[1:]
    if not options:
        return (binary,)
    if len(options) != 2:
        return None
    flag, value = options
    valid_path = flag == "-S" and _socket_path(value)
    valid_name = flag == "-L" and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", value) is not None
    if valid_path or valid_name:
        return (binary, flag, value)
    return None


async def read_tmux(ctx: CheckContext, *argv: str) -> str | None:
    command = await _configured_tmux(ctx)
    return await read_command(*command, *argv) if command is not None else None


async def read_supervisor_tmux(ctx: CheckContext, *argv: str) -> str | None:
    command = await _configured_tmux(ctx)
    if command is None:
        return None
    return await read_command(command[0], SUPERVISOR_SOCKET_OPTION, *argv)


async def is_plain_tmux(ctx: CheckContext) -> bool:
    """Does the configured tmux refuse the Supervisor option as one it does not know? (#2892)

    Only tmux's own usage text says so. A refused socket, a wrapper's refusal, silence and a timeout prove nothing.
    """
    command = await _configured_tmux(ctx)
    if command is None:
        return False
    refused = await asyncio.to_thread(
        _run_command, (command[0], SUPERVISOR_SOCKET_OPTION, "--probe-socket-state"))
    return (
        refused is not None and refused.returncode == 1 and not refused.stdout
        and any(line.startswith(b"usage: tmux ") for line in refused.stderr.splitlines())
    )


async def resolve_tmux_socket(ctx: CheckContext) -> tuple[str, ...] | None:
    command = await _configured_tmux(ctx)
    if command is None:
        return None
    output = await read_command(*command, "display-message", "-p", "#{socket_path}")
    path = (output or "").removesuffix("\n")
    if not _socket_path(path):
        return None
    return (command[0], "-S", path)


def effective_agent_user(ctx: CheckContext) -> str:
    return ctx.settings.harness_agent_user or ctx.layout.layout.agent_user


DATABASE_UNAVAILABLE = "The Synth City database is not available to this check"


async def read_database(ctx: CheckContext, read: Callable[[AsyncSession], Awaitable[object]]) -> object | None:
    """Run one read with the context's read-only session; ``None`` when the context has no database."""
    if ctx.session_factory is None:
        return None
    async with ctx.session_factory() as session:
        return await read(session)
