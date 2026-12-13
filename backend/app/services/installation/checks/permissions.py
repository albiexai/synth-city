"""Inspect Dedicated permissions and the existing tmux connection."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

from app.services.installation.engine import CheckContext, Fix

from . import DEDICATED, MachineCheck, Reading, effective_agent_user, read_command, read_tmux

PROC_ROOT = Path("/proc")
PTRACE_SCOPE = Path("/proc/sys/kernel/yama/ptrace_scope")
_REQUIRED_CAPS = (1 << 19) | (1 << 2)  # CAP_SYS_PTRACE and CAP_DAC_READ_SEARCH


async def _sudo_rule(ctx: CheckContext, *, helper: bool) -> Reading:
    enabled = ctx.settings.team_workspace_trust_helper_enabled
    if helper and not enabled:
        return Reading(
            "pass", "The agent-config helper is disabled",
            fix=Fix(kind="info", text="agent-config helper not enabled; extending it arrives with 5.0"),
        )
    if helper and any(error.partition(":")[0] in {"layout", "agent_user"} for error in ctx.layout.errors):
        return Reading("unknown", "The agent account could not be determined")
    listing = await read_command("sudo", "-n", "-l")
    if listing is None:
        return Reading("unknown", "Sudo permissions could not be listed")

    layout = ctx.layout.layout
    wrapper = str(layout.install_root / "libexec/agent-tmux")
    helper_rule = None
    if enabled:
        config = await asyncio.to_thread(lambda: ctx.settings.agent_config)
        helper_rule = f'{config.agent_config_helper_path} ""'
    allowed = {wrapper}
    if helper_rule is not None:
        allowed.add(helper_rule)
    agent_user = effective_agent_user(ctx)
    if agent_user == "root":
        return Reading("fail", "The agent account must not be root")

    grants = [line.strip() for line in listing.splitlines() if line.lstrip().startswith("(")]
    if not grants:
        return Reading("unknown", "No command grants could be read from the sudo listing")
    prefix = f"({agent_user}) NOPASSWD: "
    commands = {command.strip() for grant in grants if grant.startswith(prefix)
                for command in grant[len(prefix):].split(", ")}
    if any(not grant.startswith(prefix) for grant in grants) or commands - allowed:
        return Reading("fail", "The controller has an unexpected sudo grant")
    wanted = helper_rule if helper else wrapper
    if wanted not in commands:
        return Reading("fail", "The installation's command-scoped sudo grant is missing")
    scoped_lines = {line.strip() for line in listing.splitlines()}
    if not helper and f"Defaults!{wrapper} !use_pty" not in scoped_lines:
        return Reading("unknown", "The command-scoped sudo terminal setting could not be verified")
    return Reading("pass", "The command-scoped sudo grant is present")


async def _wrapper_rule(ctx: CheckContext) -> Reading:
    return await _sudo_rule(ctx, helper=False)


async def _helper_rule(ctx: CheckContext) -> Reading:
    return await _sudo_rule(ctx, helper=True)


async def _socket(ctx: CheckContext) -> Reading:
    output = await read_tmux(ctx, "list-sessions", "-F", "#{session_id}")
    if output is None:
        return Reading("unknown", "The tmux server could not be reached")
    return Reading("pass", "The existing tmux server is reachable")


def _inspect_ptrace(pid: str) -> Reading:
    with (PROC_ROOT / pid / "status").open(encoding="utf-8") as file:
        effective = next((line.split(":", 1)[1] for line in file if line.startswith("CapEff:")), None)
    scope = int(PTRACE_SCOPE.read_text(encoding="utf-8"))
    if effective is None or scope not in {0, 1, 2, 3}:
        return Reading("unknown", "Process tracing permissions could not be determined")
    capabilities = int(effective.strip(), 16)
    if scope == 3 or capabilities & _REQUIRED_CAPS != _REQUIRED_CAPS:
        return Reading(
            "fail", "The controller lacks cross-user process tracing permissions",
            {"ptrace_scope": str(scope)},
            Fix(kind="info", text="Review the controller service capabilities and kernel ptrace policy."),
        )
    return Reading("pass", "Cross-user process tracing is available", {"ptrace_scope": str(scope)})


async def _ptrace(ctx: CheckContext) -> Reading:
    unit = ctx.layout.layout.controller_unit
    if not unit or unit.startswith("-"):
        return Reading("unknown", "The controller service name is unavailable")
    output = await read_command("systemctl", "show", "--property=MainPID", "--", unit)
    match = re.fullmatch(r"MainPID=([1-9][0-9]*)", (output or "").strip())
    if match is None:
        return Reading("unknown", "The controller service process could not be identified")
    try:
        return await asyncio.to_thread(_inspect_ptrace, match[1])
    except (OSError, ValueError):
        return Reading("unknown", "Process tracing permissions could not be read")


CHECKS = (
    MachineCheck("permissions.agent_tmux_sudoers", _wrapper_rule, frozenset({"agent_user", "install_root"}),
                 modes=DEDICATED),
    MachineCheck("permissions.agent_config_helper", _helper_rule, modes=DEDICATED),
    MachineCheck("permissions.tmux_socket_reachable", _socket, frozenset({"mode", "install_root"})),
    MachineCheck("permissions.ptrace", _ptrace, frozenset({"controller_unit"}), modes=DEDICATED),
)
