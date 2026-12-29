"""Provider abstraction for local agent CLIs."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.services.providers.capabilities import capability_flags, normalize_capability_matrix


_MAX_TREE_DEPTH = 4
_CLI_NOT_FOUND = re.compile(r"\b(?:CLI|command|executable) (?:was )?not found\b", re.IGNORECASE)


def cli_search_path() -> str:
    """Return the effective controller PATH used to locate provider binaries."""
    path = os.environ.get("PATH")
    if path is not None:
        return path
    try:
        return os.confstr("CS_PATH") or os.defpath
    except (AttributeError, ValueError):
        return os.defpath


@dataclass(frozen=True)
class UnattendedLaunch:
    """What a Supervisor gets that never asks for permission. Codex reads only the last two fields."""

    allowed_tools: tuple[str, ...] = ()
    mcp_config: str = ""  # JSON
    settings: str = ""  # JSON
    codex_mail: tuple[str, ...] = ()  # command-line options
    codex_proof: tuple[str, ...] = ()  # goes before the command, checks its Mail server and becomes it


@dataclass(frozen=True)
class SpawnCommandOptions:
    """Provider-neutral launch options used by the tmux bridge."""

    directory: str
    mode: str = "plain"
    worktree_name: str | None = None
    session_id: str | None = None
    project_folder: str | None = None
    skip_permissions: bool = False
    prompt: str | None = None
    model: str | None = None
    profile: str | None = None
    profile_v2: str | None = None
    sandbox: str | None = None
    approval_policy: str | None = None
    search: bool | None = None
    no_alt_screen: bool = False
    dangerously_bypass_approvals_and_sandbox: bool = False
    use_last: bool = False
    platform: str = "anthropic"
    aws_region: str | None = None
    aws_profile: str | None = None
    bedrock_model: str | None = None
    agent: str | None = None
    context_tier: str | None = None
    reasoning_effort: str | None = None
    plan: bool = False
    remote: bool | None = None
    allow_all: bool = False
    no_ask_user: bool = False
    omp_slot_id: int | None = None
    omp_plain_session_id: str | None = None
    unattended: UnattendedLaunch | None = None  # only for a managed Supervisor, never for a team slot
    ask_permissions: bool = False  # ask the person, whatever the harness does by default; only for a managed Supervisor
    instructions: str | None = None  # the charter of a managed Supervisor, never for a team slot


class ProviderLaunchError(ValueError):
    """Provider launch validation error with a stable machine-readable code."""

    def __init__(self, message: str, block_code: str):
        super().__init__(message)
        self.block_code = block_code


def argv0_name(command: str) -> str:
    """Return the executable basename from a command or argv0 string."""
    parts = command.split() if command else []
    if not parts:
        return ""
    return Path(parts[0]).name.lower()


def has_binary_descendant(
    pid: str,
    binary_names: set[str],
    *,
    excluded_names: set[str] | None = None,
    _depth: int = 0,
    _visited: set[str] | None = None,
) -> bool:
    """Walk a process tree looking for a descendant executable name."""
    if _depth > _MAX_TREE_DEPTH or not pid.isdigit():
        return False
    if _visited is None:
        _visited = set()
    if pid in _visited:
        return False
    _visited.add(pid)

    excluded_names = excluded_names or set()
    try:
        result = subprocess.run(
            ["pgrep", "-a", "-P", pid],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (subprocess.SubprocessError, OSError):
        return False

    for line in result.stdout.strip().splitlines():
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        child_pid, cmdline = parts
        name = argv0_name(cmdline)
        if name in binary_names and name not in excluded_names:
            return True
        if has_binary_descendant(
            child_pid,
            binary_names,
            excluded_names=excluded_names,
            _depth=_depth + 1,
            _visited=_visited,
        ):
            return True
    return False


class AgentProvider(ABC):
    """Base class for provider-specific CLI behavior."""

    id: str
    display_name: str
    binary_name: str
    version_args: tuple[str, ...] = ("--version",)

    def get_capabilities(self) -> dict[str, bool]:
        """Return backward-compatible provider feature support flags."""
        return capability_flags(self.id)

    def get_capability_matrix(self) -> dict[str, dict[str, Any]]:
        """Return detailed provider capability metadata."""
        return normalize_capability_matrix(self.id)

    def get_capability_details(self) -> dict[str, dict[str, str]]:
        """Return richer capability metadata for UI/action state."""
        return self.get_capability_matrix()

    @abstractmethod
    def get_config_paths(self, project_path: str | None = None) -> dict[str, Any]:
        """Return important config paths for this provider."""

    @abstractmethod
    def is_process_match(self, command: str, pid: str) -> bool:
        """Return True when a tmux pane belongs to this provider."""

    @abstractmethod
    def build_spawn_command(self, options: SpawnCommandOptions) -> list[str]:
        """Build the provider CLI command for a tmux session."""

    def build_spawn_env(self, options: SpawnCommandOptions) -> dict[str, str]:
        """Provider-specific environment for the tmux session. It must hold no secret."""
        return {}

    @abstractmethod
    def get_allowed_cli_commands(self) -> list[str]:
        """Return safe command names exposed by a provider CLI API."""

    def get_backup_policy(self) -> dict[str, Any] | None:
        """Return provider backup/export/restore policy metadata, if defined."""
        return None

    def get_version(self) -> str | None:
        """Read the installed CLI version, if available."""
        binary_path = shutil.which(self.binary_name)
        if not binary_path:
            return None
        return self._probe_version(binary_path)[1]

    def _probe_version(self, binary_path: str) -> tuple[bool, str | None]:
        """Return (installed, version). Only an explicit not-found message proves absence."""
        try:
            result = subprocess.run(
                [binary_path, *self.version_args],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return True, None

        output = f"{result.stdout}\n{result.stderr}"
        if _CLI_NOT_FOUND.search(output):
            return False, None
        match = re.search(r"(\d+\.\d+\.\d+(?:[-+][\w.]+)?)", output)
        return True, match.group(1) if match else output.strip().splitlines()[0] if output.strip() else None

    def get_status(self) -> dict[str, Any]:
        """Return install/version status suitable for the API."""
        binary_path = shutil.which(self.binary_name, path=cli_search_path())
        installed, version = self._probe_version(binary_path) if binary_path else (False, None)
        status = {
            "id": self.id,
            "display_name": self.display_name,
            "binary_name": self.binary_name,
            "installed": installed,
            "binary_path": binary_path if installed else None,
            "version": version,
            "capabilities": self.get_capabilities(),
            "capability_matrix": self.get_capability_matrix(),
            "capability_details": self.get_capability_details(),
            "config_paths": self.get_config_paths(),
            "backup_policy": self.get_backup_policy(),
        }
        if binary_path and not installed:
            status["unavailable_code"] = "launcher_cli_missing"
        return status
