"""Settings in force: what the controller runs with now, and what a restart would change.

Secrets are shown only as set or not set. Their values are compared in memory and never leave this module.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from dotenv import dotenv_values
from pydantic import BaseModel, TypeAdapter

from app.config import Settings

logger = logging.getLogger(__name__)

# Both sets are written out on purpose. A new Settings field fails `classify` until it is listed in one of them.
SECRET_SETTINGS: frozenset[str] = frozenset({
    "database_url",
    "github_token",
    "github_app_private_key_path",
    "github_app_token_refresh_margin_seconds",
    "github_recovery_only_attempt",
    "github_coordination_hold_paths",
    "mail_capability_tokens_required",
    "operator_token",
    "test_instance_root",
    "test_instance_token",
})

DISPLAYABLE_SETTINGS: frozenset[str] = frozenset({
    "app_name",
    "app_version",
    "debug",
    "api_v1_prefix",
    "cors_origins",
    "cors_credentials",
    "cors_methods",
    "cors_headers",
    "installation_layout_path",
    "installation_check_interval_seconds",
    "factory_read_concurrency",
    "factory_read_requests_per_second",
    "factory_read_burst",
    "factory_read_overload_factor",
    "harness_agent_user",
    "team_workspace_trust_helper_enabled",
    "bridge_attachment_dir",
    "bridge_attachment_agent_root",
    "bridge_attachment_max_bytes",
    "bridge_attachment_retention_days",
    "bridge_attachment_max_per_session_per_day",
    "github_app_id",
    "github_app_bot_login",
    "github_dispatch_interval_seconds",
    "github_check_signal_grace_seconds",
    "github_owner_registration_grace_seconds",
    "github_leader_ack_timeout_seconds",
    "github_leader_ack_max_wait_seconds",
    "github_design_ack_multiplier",
    "github_owner_idle_timeout_seconds",
    "github_team_idle_timeout_seconds",
    "mail_request_unanswered_seconds",
    "wake_followup_enabled",
    "wake_followup_delay_seconds",
    "github_nudge_grace_seconds",
    "github_min_available_memory_mb",
    "github_stale_lease_backstop_seconds",
    "github_brief_delivery_max_nudges",
    "github_continuation_proposal_expiry_seconds",
    "github_publish_summaries_enabled",
    "github_continuation_leader_nudge_cooldown_seconds",
    "github_continuation_owner_ack_nudge_cooldown_seconds",
    "github_recovery_nudge_cooldown_seconds",
    "host",
    "port",
    "memory_diagnostics_enabled",
    "memory_diagnostics_interval_seconds",
    "test_instance",
})

DotenvState = Literal["ok", "missing", "unreadable"]


class UnclassifiedSettingError(RuntimeError):
    """A Settings field is in neither set, or in both."""


class SettingRow(BaseModel):
    name: str
    secret: bool
    value: str | None  # never set for a secret
    is_set: bool
    source: Literal["default", "dotenv", "environment"]
    restart_needed: bool
    pending_value: str | None = None  # a non-secret whose .env value differs from the value in force
    pending_change: bool = False  # a secret whose .env value differs; the value is never shown


def classify(settings_cls: type[Settings] = Settings) -> None:
    """Fail closed: every field is in exactly one set, and every listed name is a field."""
    fields = set(settings_cls.model_fields)
    problems = [
        *(f"unclassified: {name}" for name in sorted(fields - DISPLAYABLE_SETTINGS - SECRET_SETTINGS)),
        *(f"not a setting: {name}" for name in sorted((DISPLAYABLE_SETTINGS | SECRET_SETTINGS) - fields)),
        *(f"in both sets: {name}" for name in sorted(DISPLAYABLE_SETTINGS & SECRET_SETTINGS)),
    ]
    if problems:
        raise UnclassifiedSettingError("; ".join(problems))


def read_dotenv(path: Path) -> tuple[dict[str, str | None], DotenvState]:
    """The .env entries by lower-case name. An unreadable file is reported, never guessed."""
    if not path.exists():
        return {}, "missing"
    try:
        return {key.lower(): value for key, value in dotenv_values(path).items()}, "ok"
    except OSError as error:
        logger.warning("Settings file could not be read (%s)", type(error).__name__)
        return {}, "unreadable"


def _parse(settings_cls: type[Settings], name: str, raw: str | None) -> tuple[bool, Any]:
    """Parse one .env string the way Settings would. The error text is dropped: it can echo the value."""
    adapter = TypeAdapter(settings_cls.model_fields[name].annotation)
    for parse in (adapter.validate_strings, adapter.validate_json):
        try:
            return True, parse(raw if raw is not None else "")
        except Exception:  # noqa: BLE001 - a validation error can contain the raw value
            continue
    return False, None


def _render(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, dict, tuple)):
        return json.dumps(value)
    return str(value)


def settings_in_force(settings: Settings, env: Mapping[str, str], dotenv_path: Path) -> list[SettingRow]:
    """One row per setting: secrets first, then the rest, each in definition order."""
    settings_cls = type(settings)
    classify(settings_cls)
    dotenv, _state = read_dotenv(dotenv_path)
    env_names = {key.lower() for key in env}
    rows: list[SettingRow] = []
    for name, field in settings_cls.model_fields.items():
        secret = name in SECRET_SETTINGS
        current = getattr(settings, name)
        if name in env_names:
            source = "environment"
        elif name in dotenv:
            source = "dotenv"
        else:
            source = "default"
        row = SettingRow(
            name=name, secret=secret, value=None if secret else _render(current),
            is_set=current not in (None, "", [], {}), source=source, restart_needed=False,
        )
        # An environment value wins over .env, so a .env change then has no effect on the next start.
        if source != "environment":
            if name in dotenv:
                parsed, after = _parse(settings_cls, name, dotenv[name])
            else:
                parsed, after = True, field.get_default(call_default_factory=True)
            if parsed and after != current:
                row.restart_needed = True
                if secret:
                    row.pending_change = True
                else:
                    row.pending_value = _render(after)
        rows.append(row)
    return sorted(rows, key=lambda row: not row.secret)
