"""Spawn and kill agent provider sessions in tmux."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shlex
import subprocess
import uuid
from pathlib import Path

from app.services.agent_config_client import AgentConfigError, uses_agent_config
from app.services.providers import get_provider
from app.services.providers.base import ProviderLaunchError, SpawnCommandOptions
from app.services.providers.claude_code import ClaudeCodeProvider
from app.services.providers.launch_contract import option_keys_for, reasoning_efforts_for, supports_bedrock
from app.services.providers.omp_cli import (
    OMP_PROVIDER, OMP_STUB_MODEL, omp_member_argv, prepare_omp_launch, verified_omp_tmux_command,
)
from app.services.providers.pi_cli import pi_launch_model
from app.services.providers.platform_env import build_platform_env
from app.services.supervisor_sessions.tmux import SUPERVISOR_SESSION_PREFIX, supervisor_tmux_command
from app.services.team_workspace_trust import prepare_workspace_trust

logger = logging.getLogger(__name__)

_spawned_sessions: dict[str, dict] = {}
_LAUNCH_TOOLS_MARKER = "agent-tmux: launch-tools="
_PANE_IDENTITY_FORMAT = "#{pane_pid}|#{pane_id}|#{window_index}.#{pane_index}"
# Only display model identifiers, not free-form CLI arguments, URLs or account/profile ARNs.
_DISPLAY_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/#+-]{0,255}")


class SpawnSessionError(ValueError):
    """Keep completed trust changes visible when tmux cannot start the session."""

    def __init__(
        self, message: str, workspace_trust_changed: bool = False, *, outcome_uncertain: bool = False,
        session_name: str | None = None,
    ):
        super().__init__(message)
        self.workspace_trust_changed = workspace_trust_changed
        self.outcome_uncertain = outcome_uncertain
        self.session_name = session_name  # of the session that can be running


def _validate_directory(directory: str) -> str:
    dir_path = Path(directory).resolve()
    if not dir_path.is_absolute():
        raise ValueError(f"Directory must be an absolute path: {directory}")
    if ".." in Path(directory).parts:
        raise ValueError(f"Directory must not contain path traversal: {directory}")
    if not dir_path.is_dir():
        raise ValueError(f"Directory does not exist: {directory}")
    return str(dir_path)


def _session_name_for(directory: str) -> str:
    basename = Path(directory).name or "project"
    safe_basename = re.sub(r"[^a-zA-Z0-9_-]", "-", basename)
    if safe_basename.startswith(SUPERVISOR_SESSION_PREFIX):
        safe_basename = "agent-" + safe_basename.removeprefix(SUPERVISOR_SESSION_PREFIX)
    return f"{safe_basename[:20]}-{uuid.uuid4().hex[:4]}"


def _env_flags(env: dict[str, str]) -> list[str]:
    flags: list[str] = []
    for key, value in env.items():
        if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key):
            raise ValueError(f"Invalid environment variable name: {key}")
        flags += ["-e", f"{key}={value}"]
    return flags


def _launch_metadata(provider_id: str, options: SpawnCommandOptions) -> dict[str, str]:
    """Public settings selected by this launch, not inferred provider or billing state."""
    metadata: dict[str, str] = {}
    model = options.model
    if options.platform == "bedrock" and supports_bedrock(provider_id):
        metadata["platform"] = "bedrock"
        if provider_id in {"claude-code", "codex-cli"} and options.bedrock_model:
            model = options.bedrock_model
    elif provider_id == "claude-code" and options.platform == "anthropic":
        metadata["platform"] = "anthropic"
    elif provider_id == "pi-cli":
        metadata["platform"] = "openrouter"
        model = pi_launch_model(model)
    elif provider_id == OMP_PROVIDER:
        model = OMP_STUB_MODEL
    elif provider_id == "muse-cli":
        metadata["platform"] = "meta"
    elif provider_id == "antigravity-cli":
        metadata["platform"] = "google"

    if model and "model" in option_keys_for(provider_id):
        if provider_id in {"claude-code", "muse-cli", "antigravity-cli"}:
            model = model.strip()
        if _DISPLAY_MODEL.fullmatch(model) and "arn:" not in model.lower() and "://" not in model:
            metadata["model"] = model
    if options.reasoning_effort in reasoning_efforts_for(provider_id):
        metadata["reasoning_effort"] = options.reasoning_effort
    return metadata


def _launch_tools_feedback(stderr: str) -> tuple[bool | None, str]:
    markers, diagnostics = [], []
    for line in (stderr or "").splitlines():
        if line.startswith(_LAUNCH_TOOLS_MARKER):
            markers.append(line.removeprefix(_LAUNCH_TOOLS_MARKER))
        else:
            diagnostics.append(line)
    status = {"present": True, "missing": False}.get(markers[0]) if len(markers) == 1 else None
    return status, "\n".join(diagnostics)


def spawn_session(
    provider_id: str,
    options: SpawnCommandOptions,
    *,
    extra_env: dict[str, str] | None = None,
    workspace_trust_prepared: bool | None = None,
    session_name: str | None = None,
    supervisor: bool = False,
) -> dict:
    """Spawn in tmux. A supplied helper result records whether trust changed."""
    provider = get_provider(provider_id)
    if isinstance(provider, ClaudeCodeProvider):
        directory = provider.resolve_directory(options)
        options = SpawnCommandOptions(**{**options.__dict__, "directory": directory})

    directory = _validate_directory(options.directory)
    if workspace_trust_prepared is not None and Path(options.directory) != Path(directory):
        raise AgentConfigError
    options = SpawnCommandOptions(**{**options.__dict__, "directory": directory})
    if session_name is not None and not re.fullmatch(r"[a-z0-9-]{1,64}", session_name):
        raise ValueError("Invalid tmux session name")
    name = session_name if session_name is not None else _session_name_for(directory)
    if name.startswith(SUPERVISOR_SESSION_PREFIX) != supervisor:
        raise ValueError("The Supervisor session prefix is reserved for managed spawns")
    if supervisor and (
        session_name is None
        or provider.id not in {"claude-code", "codex-cli"}
        or options.mode not in {"plain", "resume"}
        or options.use_last
        or (options.mode == "resume" and not options.session_id)
    ):
        raise ValueError("A managed Supervisor requires an explicit name and a supported plain launch or an exact resume ID")
    if supervisor and extra_env:
        session_id = extra_env.get("SYNTH_CITY_SUPERVISOR_SESSION_ID", "")
        if len(extra_env) != 1 or not re.fullmatch(r"[1-9][0-9]*", session_id):
            raise ValueError("Managed Supervisor spawns accept only a session ID in extra_env")
    if provider.id == "claude-code" and options.mode == "worktree" and not options.worktree_name:
        options = SpawnCommandOptions(**{**options.__dict__, "worktree_name": name})
    if provider.id == "opencode-cli" and options.session_id is None and options.mode == "plain":
        from app.services import opencode_process_identity

        # Choose the session id so that resume is exact (#731).
        options = SpawnCommandOptions(
            **{**options.__dict__, "session_id": opencode_process_identity.new_session_id()}
        )
    command = provider.build_spawn_command(options)
    if supervisor and provider.id == "codex-cli" and extra_env:
        from app.services.agent_mail_install_service import MCP_SERVER_NAME

        # Codex clears the stdio child's environment. Forward the name from this
        # managed launch without persisting the pane's session identifier.
        # A reply with images can take 90 seconds, and Codex ends a call after 60 by itself.
        command[1:1] = [
            "--config", f'mcp_servers.{MCP_SERVER_NAME}.env_vars=["SYNTH_CITY_SUPERVISOR_SESSION_ID"]',
            "--config", f"mcp_servers.{MCP_SERVER_NAME}.tool_timeout_sec=120",
        ]
        if options.unattended is not None:
            command = [*options.unattended.codex_proof, *command]
    elif not supervisor and provider.id in {"codex-cli", "muse-cli"}:
        from app.services.agent_mail_install_service import MCP_SERVER_NAME, TEAM_MAIL_ENV_NAMES, TEAM_MAIL_SOURCE_ENV

        team_env = extra_env or {}
        mail_team_context = all(team_env.get(name) for name in TEAM_MAIL_ENV_NAMES)
        if provider.id == "codex-cli":
            if mail_team_context:
                command[1:1] = ["--config", f"mcp_servers.{MCP_SERVER_NAME}.env_vars={json.dumps(TEAM_MAIL_ENV_NAMES)}"]
        else:
            # Only the managed Mail config expands these aliases. Explicit
            # empty values prevent inherited context on ordinary launches.
            extra_env = {
                **team_env,
                **{source: team_env.get(name, "") if mail_team_context else ""
                   for name, source in TEAM_MAIL_SOURCE_ENV.items()},
            }
    provider_env = provider.build_spawn_env(options)
    if provider_env:
        extra_env = {**(extra_env or {}), **provider_env}
    if provider.id == "opencode-cli":
        from app.services import opencode_version

        # OpenCode 2 or later only; v1 and an unknown version never reach tmux.
        gate = opencode_version.opencode_version_gate()
        if not gate.ready or gate.identity is None:
            raise ProviderLaunchError(
                f"{opencode_version.BLOCK_CODE}: {opencode_version.REASON_REQUIRED}",
                opencode_version.BLOCK_CODE,
            )
        # Launch the exact binary that was probed, not whatever the tmux
        # server's PATH resolves "opencode" to.
        command[0] = gate.identity.path
    if provider.id == "pi-cli":
        from app.services.pi_mail_readiness import integration_path, pi_mail_environment, pi_mail_readiness

        ready, reason = pi_mail_readiness()
        if not ready:
            raise ProviderLaunchError(f"agent_mail_not_configured: {reason}", "agent_mail_not_configured")
        command[1:1] = ["--extension", str(integration_path() / "extension.ts")]
        extra_env = {**(extra_env or {}), **pi_mail_environment()}
    omp_session = None
    if provider.id == OMP_PROVIDER:
        member = omp_member_argv(command)
        command = prepare_omp_launch(
            options, command, team_preset_id=(extra_env or {}).get("SYNTH_CITY_TEAM_PRESET_ID"),
        )
        if member is not None:
            omp_session = Path(member.selector).stem.rsplit("_", 1)[-1] if member.resumed else member.selector
            # tmux atomically refuses a second pane for a running slot or standalone session.
            # Keep raw session IDs out of the tmux name.
            name = (f"omp-slot-{options.omp_slot_id}" if options.omp_slot_id is not None
                    else "omp-" + hashlib.sha256(omp_session.encode()).hexdigest()[:20])
    shell_command = " ".join(shlex.quote(part) for part in command)

    platform_env = build_platform_env(
        options.platform,
        region=options.aws_region,
        aws_profile=options.aws_profile,
        model=options.bedrock_model,
        provider_id=provider.id,
    )
    env_flags = _env_flags(platform_env)
    if extra_env:
        env_flags += _env_flags(extra_env)

    team_spawn = bool(extra_env and extra_env.get("SYNTH_CITY_TEAM_SLOT_ID"))
    trust_changed = bool(workspace_trust_prepared)
    if team_spawn and workspace_trust_prepared is None:
        if uses_agent_config(provider.id):
            raise AgentConfigError
        trust_changed = prepare_workspace_trust(provider.id, directory)

    if supervisor:
        tmux_command = supervisor_tmux_command()
    else:
        tmux_command = verified_omp_tmux_command() if provider.id == OMP_PROVIDER else ["tmux"]
    try:
        result = subprocess.run(
            [
                *tmux_command,
                "new-session",
                "-d",
                "-s",
                name,
                "-c",
                directory,
                "-P",
                "-F",
                _PANE_IDENTITY_FORMAT,
                *env_flags,
                shell_command,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        tools_status, stderr = _launch_tools_feedback(result.stderr) if team_spawn else (None, result.stderr)
        if result.returncode != 0:
            raise SpawnSessionError(f"tmux new-session failed: {stderr.strip()}", trust_changed)
        identity = re.fullmatch(r"([1-9][0-9]*)\|(%[0-9]+)\|([0-9]+\.[0-9]+)", result.stdout.strip())
    except FileNotFoundError:
        raise SpawnSessionError("tmux is not installed or not in PATH", trust_changed)
    except subprocess.TimeoutExpired as exc:
        raise SpawnSessionError(
            "tmux new-session timed out", trust_changed, outcome_uncertain=True, session_name=name,
        ) from exc

    pane_pid = int(identity[1]) if identity else None
    target = f"{name}:{identity[3]}" if identity else f"{name}:0.0"
    if not supervisor:
        _spawned_sessions[name] = {
            "provider": provider.id,
            "mode": options.mode,
            "directory": directory,
            "worktree_name": options.worktree_name or (name if options.mode == "worktree" else None),
            "tmux_target": target,
            "pane_id": identity[2] if identity else None,
            "pane_pid": pane_pid,
            "launch_metadata": _launch_metadata(provider.id, options),
        }

    logger.info("Spawned %s session %s in %s (mode=%s)", provider.id, name, directory, options.mode)
    return {
        "provider": provider.id,
        "provider_display_name": provider.display_name,
        "tmux_target": target,
        "session_name": name,
        "pane_id": identity[2] if identity else None,
        "pane_pid": pane_pid,
        "workspace_trust_changed": trust_changed,
        **({"tools_on_launch_path": tools_status} if team_spawn else {}),
        **({"session_id": options.session_id} if provider.id == "opencode-cli" else {}),
        **({"session_id": omp_session} if omp_session else {}),
    }


def kill_session(session_name: str, cleanup_worktree: bool = False, *, supervisor: bool = False) -> dict:
    """Kill a tmux session and optionally clean up a Claude Code worktree."""
    if supervisor and not session_name.startswith(SUPERVISOR_SESSION_PREFIX):
        raise ValueError("A managed Supervisor name is required")
    tmux_command = supervisor_tmux_command() if supervisor else ("tmux",)
    metadata = _spawned_sessions.get(session_name) if not supervisor else None
    target = f"={session_name}" if supervisor else session_name
    try:
        result = subprocess.run(
            [*tmux_command, "kill-session", "-t", target],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return {"killed": False, "error": result.stderr.strip()}
    except FileNotFoundError:
        return {"killed": False, "error": "tmux is not installed or not in PATH"}
    except subprocess.TimeoutExpired:
        return {"killed": False, "error": "tmux kill-session timed out"}

    if cleanup_worktree and metadata and metadata.get("provider") == "claude-code" and metadata["mode"] == "worktree":
        worktree_name = metadata.get("worktree_name")
        directory = metadata["directory"]
        if worktree_name:
            try:
                subprocess.run(
                    ["git", "-C", directory, "worktree", "remove", worktree_name, "--force"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
            except Exception:
                logger.warning("Failed to remove worktree %s in %s", worktree_name, directory)

    if not supervisor:
        _spawned_sessions.pop(session_name, None)
    logger.info("Killed session %s", session_name)
    return {"killed": True}


def get_spawned_sessions() -> dict[str, dict]:
    return _spawned_sessions
