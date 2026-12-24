"""Inspect Dedicated permissions and the existing tmux connection."""
from __future__ import annotations

import asyncio
import os
import pty
import pwd
import re
import subprocess
from pathlib import Path

from app.services.installation.engine import CheckContext, Fix
from app.services.user_sessions import missing_signin_settings

from . import (
    DEDICATED, MachineCheck, Reading, effective_agent_user, is_plain_tmux, read_command, read_supervisor_tmux, read_tmux,
)

PROC_ROOT = Path("/proc")
PTRACE_SCOPE = Path("/proc/sys/kernel/yama/ptrace_scope")
_REQUIRED_CAPS = (1 << 19) | (1 << 2)  # CAP_SYS_PTRACE and CAP_DAC_READ_SEARCH


def _probe_wrapper_terminal(controller_user: str, agent_user: str, wrapper: str) -> bool:
    try:
        if pwd.getpwnam(controller_user).pw_uid != os.getuid():
            return False
        master, slave = pty.openpty()
        try:
            terminal = os.fstat(slave)
            expected = f"agent-tmux-stdin-tty={terminal.st_dev}:{terminal.st_ino}:{terminal.st_rdev}\n"
            # Give sudo the same controlling terminal and stdio layout as a relay attach.
            # An old wrapper sees -V first, so tmux exits without contacting a server.
            result = subprocess.run(
                ("setsid", "--ctty", "--wait", "--", "sudo", "-n", "-u", agent_user, "--",
                 wrapper, "-V", "--probe-stdin-tty"),
                stdin=slave, stdout=slave, stderr=subprocess.PIPE, timeout=3,
                env={"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C", "TERM": "xterm-256color"},
            )
        finally:
            os.close(slave)
            os.close(master)
    except (KeyError, OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stderr == expected.encode("ascii")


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
    if not helper:
        version = await read_command("sudo", "--version")
        if (version or "").startswith("sudo-rs"):
            if await asyncio.to_thread(_probe_wrapper_terminal, layout.controller_user, agent_user, wrapper):
                return Reading("pass", "sudo-rs does not insert a terminal")
            return Reading(
                "unknown", "The sudo-rs terminal behavior could not be verified",
                fix=Fix(kind="info", text=(
                    "Verify that sudo-rs leaves the terminal connected through the wrapper. "
                    "Follow the attach-and-resize steps in Checking a setup in docs/features/agent-bridge.md."
                )),
            )
        scoped_lines = {line.strip() for line in listing.splitlines()}
        if f"Defaults!{wrapper} !use_pty" not in scoped_lines:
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
    if not ctx.settings.signin_required and missing_signin_settings(ctx.settings):
        return Reading("pass", "The existing tmux server is reachable")
    status = (await read_supervisor_tmux(ctx, "--probe-socket-state") or "").strip()
    if status == "absent":
        if ctx.layout.layout.mode == "dedicated":
            return Reading(
                "fail", "The dedicated Supervisor tmux server is not running",
                fix=Fix(kind="info", text=(
                    "Install and start the independent Supervisor tmux service. "
                    "Follow the dedicated Supervisor setup in the Installation guide."
                )),
            )
        return Reading("pass", "The Supervisor tmux server is configured to start on launch")
    if status == "present" and await read_supervisor_tmux(ctx, "list-sessions", "-F", "#{session_id}") is not None:
        return Reading("pass", "The ordinary and Supervisor tmux servers are reachable")
    if ctx.settings.signin_required and ctx.layout.layout.mode == "quick_start" and await is_plain_tmux(ctx):
        return Reading("pass", "The tmux server is reachable. Plain tmux cannot run managed Supervisors")
    return Reading("unknown", "The Supervisor tmux server could not be verified")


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
