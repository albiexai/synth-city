"""Codex CLI provider implementation."""
from __future__ import annotations

import json
import os
from pathlib import Path

from app.services.providers.base import (
    AgentProvider,
    ProviderLaunchError,
    SpawnCommandOptions,
    argv0_name,
    has_binary_descendant,
)
from app.services.providers.launch_contract import CODEX_REASONING_EFFORTS
from app.services.providers.platform_env import PLATFORM_BEDROCK
from app.utils.path_utils import scoped_user_home


CODEX_BEDROCK_MODEL_PROVIDER = 'model_provider="amazon-bedrock"'


def get_codex_home() -> Path:
    """Return CODEX_HOME, defaulting to ~/.codex. A scoped user's home wins over the controller's own CODEX_HOME."""
    scoped = scoped_user_home()
    if scoped is not None:
        return scoped / ".codex"
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()


class CodexCliProvider(AgentProvider):
    id = "codex-cli"
    display_name = "Codex"
    binary_name = "codex"
    version_args = ("--version",)

    def get_backup_policy(self) -> dict:
        return {
            "provider": self.id,
            "export_supported": True,
            "automatic_restore_supported": False,
            "restore_mode": "manual_review",
            "included": [
                "config.toml with secret-like assignments redacted",
                "*.config.toml profile files with secret-like assignments redacted",
                "rules/*.rules files with secret-like assignments redacted",
                "redacted provider inventory metadata",
            ],
            "excluded": [
                "auth.json",
                "history.jsonl",
                "models_cache.json",
                "*.sqlite and related SQLite sidecar files",
                "raw cache payloads and prompt text",
            ],
            "restore_refusal_reasons": [
                "Codex auth, history, cache, and local state are intentionally excluded from exports.",
                "Automatic restore could overwrite active Codex state without a stable provider-owned restore API.",
            ],
        }

    def get_config_paths(self, project_path: str | None = None) -> dict:
        home = get_codex_home()
        return {
            "root": str(home),
            "user_config": str(home / "config.toml"),
            "auth": str(home / "auth.json"),
            "history": str(home / "history.jsonl"),
            "models_cache": str(home / "models_cache.json"),
            "rules": str(home / "rules"),
        }

    def is_process_match(self, command: str, pid: str) -> bool:
        name = argv0_name(command)
        if name == "codex":
            return True
        if name in {"codex-exec-server", "codex-cli"}:
            return False
        if name == "node":
            return has_binary_descendant(
                pid,
                {"codex"},
                excluded_names={"codex-exec-server"},
            )
        return False

    def build_spawn_command(self, options: SpawnCommandOptions) -> list[str]:
        if options.mode not in {"plain", "resume", "fork"}:
            raise ValueError(f"Unsupported Codex mode: {options.mode}")

        command = ["codex", "--cd", options.directory]
        if options.platform == PLATFORM_BEDROCK:
            command += ["--config", CODEX_BEDROCK_MODEL_PROVIDER]
        if options.reasoning_effort:
            if options.reasoning_effort not in CODEX_REASONING_EFFORTS:
                allowed = ", ".join(CODEX_REASONING_EFFORTS)
                raise ProviderLaunchError(
                    f"Unsupported Codex reasoning_effort: {options.reasoning_effort}. "
                    f"Expected one of: {allowed}",
                    "invalid_reasoning_effort",
                )
            command += ["--config", f'model_reasoning_effort="{options.reasoning_effort}"']

        effective_model = (
            options.bedrock_model
            if options.platform == PLATFORM_BEDROCK and options.bedrock_model
            else options.model
        )
        if effective_model:
            command += ["--model", effective_model]
        if options.profile:
            command += ["--profile", options.profile]
        if options.profile_v2:
            command += ["--profile-v2", options.profile_v2]
        if options.sandbox:
            command += ["--sandbox", options.sandbox]
        if options.approval_policy:
            command += ["--ask-for-approval", options.approval_policy]
        if options.search:
            command.append("--search")
        if options.no_alt_screen:
            command.append("--no-alt-screen")
        if options.instructions:
            # A JSON string is a TOML string too. Quoted, no character of the text can end the value.
            command += ["--config", f"developer_instructions={json.dumps(options.instructions)}"]
        if options.unattended is not None:
            command += [
                "--ask-for-approval", "never", "--sandbox", "workspace-write",
                "--config", "sandbox_workspace_write.network_access=true",
                "--config", "sandbox_workspace_write.writable_roots=[]", *options.unattended.codex_mail,
            ]
        elif options.dangerously_bypass_approvals_and_sandbox:
            command.append("--dangerously-bypass-approvals-and-sandbox")
        elif options.ask_permissions:
            # Codex asks when a command must leave its sandbox, so a settings file must not switch the sandbox off.
            # Without the reviewer, another model can answer instead of the person.
            command += [
                "--ask-for-approval", "on-request", "--sandbox", "read-only", "--config", 'approvals_reviewer="user"',
            ]

        if options.mode in {"resume", "fork"}:
            command.append(options.mode)
            if options.use_last:
                command.append("--last")
            elif options.session_id:
                command.append(options.session_id)
            else:
                raise ValueError(f"session_id or use_last is required for Codex {options.mode} mode")

        if options.prompt:
            command.append(options.prompt)
        return command

    def get_allowed_cli_commands(self) -> list[str]:
        return ["doctor", "mcp", "plugin", "features"]
