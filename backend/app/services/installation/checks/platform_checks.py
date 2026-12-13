"""Check localhost configuration and WSL service setup."""
from __future__ import annotations

import asyncio
import configparser
import ipaddress
from pathlib import Path

from app.services.installation.engine import CheckContext, Fix

from . import RECOMMENDED, MachineCheck, Reading

WSL_CONFIG = Path("/etc/wsl.conf")


async def _loopback(ctx: CheckContext) -> Reading:
    host = ctx.settings.host
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        if host.lower() == "localhost":
            loopback = True
        else:
            return Reading("unknown", "The configured host is not a loopback name or literal address")
    if not loopback:
        return Reading(
            "warn", "The configured listen address is not loopback",
            fix=Fix(kind="info", text="Bind the controller to a loopback address and use an SSH tunnel for remote access."),
        )
    return Reading("pass", "The configured listen address is loopback")


def _wsl_configured() -> bool:
    config = configparser.ConfigParser(interpolation=None)
    with WSL_CONFIG.open(encoding="utf-8") as file:
        config.read_file(file)
    return config.getboolean("boot", "systemd", fallback=False)


async def _wsl(ctx: CheckContext) -> Reading | list[Reading]:
    if not ctx.layout.layout.wsl:
        return []
    try:
        enabled = await asyncio.to_thread(_wsl_configured)
    except (OSError, UnicodeError, ValueError, configparser.Error):
        return Reading("unknown", "WSL systemd configuration could not be read")
    if not enabled:
        return Reading(
            "warn", "Systemd is disabled in this WSL distribution",
            fix=Fix(kind="info", text="Set systemd=true under [boot] in /etc/wsl.conf, then restart WSL."),
        )
    return Reading("warn", "Systemd is enabled, and a WSL shutdown stops the factory")


CHECKS = (
    MachineCheck("network.loopback_only", _loopback, required_modes=RECOMMENDED),
    MachineCheck("platform.wsl_systemd", _wsl, frozenset({"wsl"}), required_modes=RECOMMENDED),
)
