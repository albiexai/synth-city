"""Controller adapter for the fixed, trust-only agent configuration helper."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from app.config import settings
from app.services.team_workspace_trust import _primary_checkout, _workspace_under_root

_PROVIDERS = frozenset({"codex-cli", "claude-code"})


class AgentConfigError(ValueError):
    code = "agent_config_refused"
    message = "Workspace trust could not be prepared. Check the agent configuration helper."

    def __init__(self) -> None:
        super().__init__(self.message)


class AgentConfigBusy(AgentConfigError):
    code = "agent_config_busy"
    message = "Folder trust is pending because the agent's configuration is busy. Launch again to retry."


def uses_agent_config(provider: str) -> bool:
    return settings.team_workspace_trust_helper_enabled and provider in _PROVIDERS


def resolve_claude_checkout(folder: str) -> str:
    """Use the writer's work-root checks and primary checkout resolution."""
    try:
        work_root = Path(settings.agent_config.agent_config_work_root)
        workspace = _workspace_under_root(Path(folder), work_root)
        return str(_primary_checkout(workspace, work_root=work_root))
    except (OSError, ValueError, subprocess.SubprocessError):
        raise AgentConfigError from None


def prepare_workspace_trust_via_helper(provider: str, folder: str) -> bool:
    if provider not in _PROVIDERS:
        raise AgentConfigError
    return _run_agent_config({"operation": "folder_trust", "provider": provider, "folder": folder})


def prepare_dispatch_git_trust_via_helper(folder: str, repo: str, identity: tuple[int, int]) -> bool:
    return _run_agent_config({"operation": "dispatch_git_trust", "folder": folder, "repo": repo,
                              "device": identity[0], "inode": identity[1]})


def restore_dispatch_group_access_via_helper(folder: str, repo: str, identity: tuple[int, int]) -> bool:
    """#2394: the agent user gives the shared group access to its files in one dispatch worktree."""
    # A worktree can hold tens of thousands of entries, for example a node_modules folder.
    return _run_agent_config({"operation": "restore_group_access", "folder": folder, "repo": repo,
                              "device": identity[0], "inode": identity[1]}, timeout=120)


def _run_agent_config(request: dict[str, str | int], *, timeout: int = 6) -> bool:
    try:
        result = subprocess.run(
            settings.agent_config.command(), input=json.dumps(request), capture_output=True, encoding="utf-8", check=False,
            cwd="/", env={"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"}, timeout=timeout,
        )
        lines = result.stdout.splitlines()
        reply = json.loads(lines[0]) if len(lines) == 1 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        raise AgentConfigError from None
    if (result.returncode == 75 and isinstance(reply, dict) and reply.keys() == {"ok", "error"}
            and reply["ok"] is False and reply["error"] == "agent_config_busy"):
        raise AgentConfigBusy
    if (result.returncode == 0 and isinstance(reply, dict) and reply.keys() == {"ok", "changed"}
            and reply["ok"] is True and isinstance(reply["changed"], bool)):
        return reply["changed"]
    raise AgentConfigError
