"""Shared bounded configuration decisions; never credential or session proof."""
from typing import Any

from app.models.provider_operations_schemas import Check, Configuration

# Kept equal to app.services.opencode_version.REASON_REQUIRED and BLOCK_CODE.
# This module stays free of process probes, so the strings are not imported.
OPENCODE_VERSION_REASON = "OpenCode 2 or later is required"
OPENCODE_VERSION_CODE = "opencode_version_unsupported"

# Antigravity CLI launch gates that stay closed until their evidence exists, in order. #736 installs
# Agent Mail for agy, but a Mail tool call through agy and its registration are not proven. Onboarding
# (terms and data-use choices) belongs to the user: no completion signal is proven (#952), so it is
# never read, guessed or preset here.
# A Mail tool call through agy is not proven (#993); lifting this gate is #994.
ANTIGRAVITY_UNPROVEN_GATES = (
    "Agent Mail for Antigravity CLI is installed, but its Mail tool calls and registration are not proven yet",
)
# Checked from agy's own onboarding signal (#995); the terms and data-use choices stay the user's.
ANTIGRAVITY_ONBOARDING_REASON = (
    "Complete Antigravity CLI onboarding (terms and data-use choices) once as this user before launching agents")


class _VersionAccepted:
    """Install status view that leaves the OpenCode version to its own check."""

    def __init__(self, status: Any):
        self._status = status

    def __getattr__(self, name: str) -> Any:
        if name == "opencode_version_ready":
            return True
        return getattr(self._status, name)


def agent_mail_ready_reason(provider: str, install_status: Any) -> str | None:
    if provider == "omp-cli":
        return None if getattr(install_status, "omp_mail_ready", False) is True else (
            getattr(install_status, "omp_mail_reason", None) or "oh-my-pi Agent Mail extension is not ready"
        )
    if provider == "pi-cli":
        return None if getattr(install_status, "pi_mail_ready", False) else (
            getattr(install_status, "pi_mail_reason", None) or "Pi Agent Mail extension is not ready"
        )
    if provider == "claude-code":
        if not install_status.claude_code_mcp_installed:
            return "Claude Code Agent Mail MCP is not installed"
        if install_status.claude_code_hooks_missing:
            return "Claude Code Agent Mail hooks are missing"
        return None
    if provider == "muse-cli":
        if not install_status.muse_cli_available:
            return "Muse Code is not available on this machine"
        if not install_status.muse_mcp_installed:
            return "Muse Code Agent Mail MCP is not installed"
        if install_status.muse_hooks_missing:
            return "Muse Code Agent Mail hooks are missing"
        return None
    if provider == "antigravity-cli":
        if not getattr(install_status, "antigravity_cli_available", False):
            return "Antigravity CLI is not available on this machine"
        if not getattr(install_status, "antigravity_mcp_installed", False):
            return "Antigravity CLI Agent Mail MCP is not installed"
        if getattr(install_status, "antigravity_hooks_missing", ["unknown"]):
            return "Antigravity CLI Agent Mail hooks are missing"
        # Fail closed: no member is ready while any gate is unproven.
        if ANTIGRAVITY_UNPROVEN_GATES:
            return ANTIGRAVITY_UNPROVEN_GATES[0]
        from app.services.providers.antigravity_cli import antigravity_onboarding_complete
        if not antigravity_onboarding_complete():
            return ANTIGRAVITY_ONBOARDING_REASON
        return None
    if provider == "codex-cli":
        if not install_status.codex_cli_available:
            return "Codex CLI is not available on this machine"
        if not install_status.codex_mcp_installed:
            return "Codex Agent Mail MCP is not installed"
        if install_status.codex_hooks_missing:
            return "Codex Agent Mail hooks are missing"
        return None
    if provider == "copilot-cli":
        if not getattr(install_status, "copilot_cli_available", False):
            return "GitHub Copilot CLI is not available on this machine"
        if not getattr(install_status, "copilot_mcp_installed", False):
            return "GitHub Copilot CLI Agent Mail MCP is not installed"
        if getattr(install_status, "copilot_hooks_missing", []):
            return "GitHub Copilot CLI Agent Mail hooks are missing"
        return None
    if provider == "opencode-cli":
        if not getattr(install_status, "opencode_cli_available", False):
            return "OpenCode CLI is not available on this machine"
        if getattr(install_status, "opencode_version_ready", False) is not True:
            return OPENCODE_VERSION_REASON
        if not getattr(install_status, "opencode_mcp_installed", False):
            return "OpenCode Agent Mail MCP is not installed"
        if getattr(install_status, "opencode_plugin_events_missing", []):
            return "OpenCode Agent Mail plugin is missing or incomplete"
        return None
    return None


def configuration_readiness(provider_id: str, display_name: str, installed: bool | None, install_status: Any) -> Configuration:
    if installed is not None and type(installed) is not bool:
        installed = None
    if provider_id == "omp-cli":
        from app.services.providers.base import ProviderLaunchError
        from app.services.providers.omp_cli import isolated_omp_root

        try:
            isolated_omp_root()
        except ProviderLaunchError as exc:
            return Configuration(state="blocked", checks=[Check(
                state="blocked", code=exc.block_code, reason=str(exc), source="providers/omp_cli.py",
            )])
        mail_ready = getattr(install_status, "omp_mail_ready", None)
        if installed is False:
            check = Check(state="blocked", code="provider_unavailable",
                          reason="oh-my-pi is not available on this machine.", source="providers/omp_cli.py")
        elif mail_ready is False:
            check = Check(state="blocked", code="agent_mail_not_configured",
                          reason="oh-my-pi Agent Mail prerequisites are not ready.", source="omp_mail_readiness.py")
        elif installed is None or mail_ready is not True:
            check = Check(state="unknown", code="mail_check_unavailable",
                          reason="Pinned oh-my-pi Agent Mail readiness could not be observed.",
                          source="omp_mail_readiness.py")
        else:
            check = Check(state="ready", code="omp_isolated_stub",
                          reason="The pinned isolated stub and Agent Mail extension passed readiness.",
                          source="omp_mail_readiness.py")
        return Configuration(state=check.state, checks=[check])
    binary = Check(state="unknown" if installed is None else "ready" if installed else "blocked", code="binary_unknown" if installed is None else "binary_installed" if installed else "provider_unavailable", reason="Binary availability was not observed." if installed is None else "Provider binary is installed." if installed else f"{display_name} is not available on this machine", source="providers/base.py:get_status")
    fields = {
        "claude-code": {"claude_code_mcp_installed": bool, "claude_code_hooks_missing": list},
        "codex-cli": {"codex_cli_available": bool, "codex_mcp_installed": bool, "codex_hooks_missing": list},
        "copilot-cli": {"copilot_cli_available": bool, "copilot_mcp_installed": bool, "copilot_hooks_missing": list},
        "opencode-cli": {"opencode_cli_available": bool, "opencode_mcp_installed": bool, "opencode_plugin_events_missing": list, "opencode_version_ready": bool},
        "pi-cli": {"pi_mail_ready": bool},
        "muse-cli": {"muse_cli_available": bool, "muse_mcp_installed": bool, "muse_hooks_missing": list},
        "antigravity-cli": {"antigravity_cli_available": bool, "antigravity_mcp_installed": bool,
                            "antigravity_hooks_missing": list},
    }
    expected = fields.get(provider_id)
    if expected is None or (install_status is not None and any(type(getattr(install_status, name, None)) is not kind for name, kind in expected.items())):
        install_status = None
    if install_status is None:
        mail = Check(state="unknown", code="mail_check_unavailable", reason="Agent Mail configuration could not be observed.", source="agent_mail_install_service.py:get_install_status")
    else:
        # The OpenCode version has its own check below, so the Mail check does not repeat it.
        reason = agent_mail_ready_reason(provider_id, _VersionAccepted(install_status) if provider_id == "opencode-cli" else install_status)
        # Pi diagnostics are reduced to a reviewed safe summary in this public projection.
        if reason and provider_id == "pi-cli":
            reason = "Pi Agent Mail extension runtime prerequisites are not ready."
        mail = Check(state="unknown" if reason else "ready", code="agent_mail_not_configured" if reason else "agent_mail_configured", reason=(reason + ". Positive launch evidence is missing; legacy flags do not distinguish absence from a failed probe.") if reason else "Agent Mail launch prerequisites are configured.", source="agent_team_service.py:_agent_mail_ready_reason")
    checks = [binary, mail]
    if provider_id == "opencode-cli" and install_status is not None and install_status.opencode_version_ready is not True:
        # Added only when it blocks, so a ready catalog keeps its frozen shape.
        checks.append(Check(state="blocked", code=OPENCODE_VERSION_CODE, reason=OPENCODE_VERSION_REASON, source="opencode_version.py:opencode_version_gate"))
    # A completed legacy check without positive Mail evidence blocks launch,
    # while its underlying observation remains unknown (not verified absence).
    state = "blocked" if binary.state == "blocked" or any(c.code == OPENCODE_VERSION_CODE for c in checks) or (install_status is not None and mail.code == "agent_mail_not_configured") else "unknown" if any(c.state == "unknown" for c in checks) else "ready"
    return Configuration(state=state, checks=checks)
