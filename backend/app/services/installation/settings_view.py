"""Settings in force: what the controller runs with now, and what a restart would change.

Secrets are shown only as set or not set. Their values are compared in memory and never leave this module.
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from dotenv import dotenv_values
from pydantic import BaseModel, ValidationError, model_serializer
from pydantic_settings import DotEnvSettingsSource, EnvSettingsSource, SettingsError
from pydantic_settings.sources.utils import parse_env_vars

from app.config import BUILT_IN_SESSION_LIMITS, RETIRED_SETTINGS, SLACK_SETTINGS, Settings

logger = logging.getLogger(__name__)

# Both sets are written out on purpose. A new Settings field fails `classify` until it is listed in one of them.
SECRET_SETTINGS: frozenset[str] = frozenset({
    "database_url",
    "github_token",
    "github_oauth_client_id",
    "github_oauth_client_secret",
    "github_oauth_base_url",
    "github_api_base_url",
    "github_app_private_key_path",
    "github_app_token_refresh_margin_seconds",
    "github_recovery_only_attempt",
    "github_coordination_hold_paths",
    "mail_capability_tokens_required",
    "operator_token",
    "signin_required",  # retired: it can hold anything
    "slack_app_token",
    "slack_bot_token",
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
    "github_device_flow_enabled",
    "synth_city_public_url",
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
    "user_session_idle_minutes",
    "user_session_max_hours",
    "mobile_session_idle_minutes",
    "mobile_session_max_hours",
    "github_recovery_nudge_cooldown_seconds",
    "supervisor_permission_modes",
    "host",
    "port",
    "memory_diagnostics_enabled",
    "memory_diagnostics_interval_seconds",
    "test_instance",
})

DotenvState = Literal["ok", "missing", "unreadable", "invalid"]


class UnclassifiedSettingError(RuntimeError):
    """A Settings field is in neither set, or in both."""


class SettingRow(BaseModel):
    name: str
    env_name: str
    env_line: str
    secret: bool
    value: str | None  # never set for a secret
    is_set: bool
    # "unknown" when .env cannot be read: the file may be where the value came from.
    source: Literal["default", "dotenv", "environment", "unknown"]
    restart_needed: bool
    pending_value: str | None = None  # a non-secret whose .env value differs from the value in force
    pending_change: bool = False  # a secret whose .env value differs; the value is never shown
    forced_by: str | None = None  # what decides this value, whatever .env says; left out when nothing does
    no_longer_used: bool = False  # a retired setting that is still set; left out for every other setting

    @model_serializer(mode="wrap")
    def _leave_out_unused_notes(self, handler):
        row = handler(self)
        if self.forced_by is None:
            del row["forced_by"]
        if not self.no_longer_used:
            del row["no_longer_used"]
        return row


class SettingsReport(BaseModel):
    dotenv: DotenvState
    invalid_fields: list[str] = []  # names only: a refused value is never shown
    rows: list[SettingRow]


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
    """Read the .env entries with their original spelling for the Settings source."""
    if not path.exists():
        return {}, "missing"
    try:
        return dict(dotenv_values(path)), "ok"
    except Exception as error:  # noqa: BLE001 - a decode error can quote the file
        logger.warning("Settings file could not be read (%s)", type(error).__name__)
        return {}, "unreadable"


def _refused_fields(error: Exception) -> list[str]:
    """The names of the refused fields, and nothing else: the messages can echo the values."""
    if isinstance(error, ValidationError):
        return sorted({str(item["loc"][0]) for item in error.errors() if item["loc"]})
    match = re.search(r'field "([^"]+)"', str(error))  # SettingsError: "error parsing value for field "x" ..."
    return [match.group(1)] if match else []


class _CapturedEnv(EnvSettingsSource):
    def __init__(self, settings_cls: type[Settings], env: Mapping[str, str]):
        self.captured = env
        super().__init__(settings_cls)

    def _load_env_vars(self):
        return self.parse_values(self.captured)

    def parse_values(self, values: Mapping[str, str | None]):
        return parse_env_vars(values, self.case_sensitive, self.env_ignore_empty, self.env_parse_none_str)

    def names_for(self, name: str) -> list[str]:
        field = self.settings_cls.model_fields[name]
        return [env_name for _, env_name, _ in self._extract_field_info(field, name)]


def _after_restart(
    settings_cls: type[Settings], dotenv: Mapping[str, str | None], env: Mapping[str, str],
) -> tuple[Settings | None, list[str]]:
    """What the next start would load, built by the model's own sources on the data already captured.

    The real environment source and the real .env source run on the one read of .env and on the process
    environment, in startup's order. Decoding of list values, environment precedence, undeclared entries and
    constraints are then startup's own, not a copy. The second value lists the fields the controller would
    refuse, by name only. A refused file means the controller would not start.
    """
    class _CapturedDotenv(DotEnvSettingsSource):
        def _read_env_files(self):
            return parse_env_vars(dotenv, self.case_sensitive, self.env_ignore_empty, self.env_parse_none_str)

    class _AtNextStart(settings_cls):  # type: ignore[valid-type, misc]
        @classmethod
        def settings_customise_sources(cls, settings_cls_, init_settings, env_settings, dotenv_settings, file_secret_settings):
            return (_CapturedEnv(settings_cls_, env), _CapturedDotenv(settings_cls_, env_file=None))

    try:
        return _AtNextStart(_env_file=None), []  # no file is opened: the captured read stands in for it
    except (ValidationError, SettingsError) as error:
        return None, _refused_fields(error)
    except Exception as error:  # noqa: BLE001
        logger.warning("Settings file could not be validated (%s)", type(error).__name__)
        return None, []


def _in_force(name: str, value: Any) -> Any:
    """An unset session limit is shown as the number that applies."""
    return BUILT_IN_SESSION_LIMITS.get(name) if value is None else value


def _render(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, dict, tuple)):
        return json.dumps(value)
    return str(value)


_UNQUOTED_VALUE = re.compile(r"[A-Za-z0-9_./:@%+=,-]+")
_DOTENV_ESCAPES = str.maketrans({"\\": r"\\", '"': r'\"', "\n": r"\n", "\r": r"\r", "\t": r"\t"})


def _env_line(name: str, value: str | None) -> str:
    if not value:
        return f"{name}="
    if _UNQUOTED_VALUE.fullmatch(value):
        return f"{name}={value}"
    # python-dotenv expands variables even in quotes. An empty-name default
    # emits a literal dollar sign, and expansion does not scan it a second time.
    escaped = value.translate(_DOTENV_ESCAPES).replace("${", "${:-$}{")
    return f'{name}="{escaped}"'


def settings_report(settings: Settings, env: Mapping[str, str], dotenv_path: Path) -> SettingsReport:
    """One row per setting: secrets first, then the rest, each in definition order. .env is read once.

    A retired setting has a row only while it is set.
    """
    settings_cls = type(settings)
    classify(settings_cls)
    dotenv, state = read_dotenv(dotenv_path)
    env_source = _CapturedEnv(settings_cls, env)
    dotenv_names = env_source.parse_values(dotenv)
    after, invalid = (None, [])
    if state == "ok":
        after, invalid = _after_restart(settings_cls, dotenv, env)
        if after is None:
            state = "invalid"
    elif state == "missing":  # no file: the next start uses the defaults and the environment
        after, invalid = _after_restart(settings_cls, {}, env)
    exported_slack = {name.lower() for name in settings.exported_slack_names}
    rows: list[SettingRow] = []
    for name in settings_cls.model_fields:
        retired = name in RETIRED_SETTINGS
        if retired and getattr(settings, name) is None:
            continue
        secret = name in SECRET_SETTINGS
        current = _in_force(name, getattr(settings, name))
        candidates = env_source.names_for(name)
        env_name = candidates[0] if env_source.case_sensitive else candidates[0].upper()
        if name in exported_slack or any(candidate in env_source.env_vars for candidate in candidates):
            source = "environment"
        elif state == "unreadable":
            source = "unknown"
        else:
            source = "dotenv" if any(candidate in dotenv_names for candidate in candidates) else "default"
        value = None if secret else _render(current)
        row = SettingRow(
            name=name, env_name=env_name, env_line=_env_line(env_name, value), secret=secret, value=value,
            is_set=retired or current not in (None, "", [], {}), source=source, restart_needed=False,
            forced_by="required sign-in" if name == "mail_capability_tokens_required" else None, no_longer_used=retired,
        )
        # One exported Slack token keeps both off, at the next start too.
        kept_off = bool(exported_slack) and name in SLACK_SETTINGS
        # An environment value wins over .env. With no usable prediction there is no restart claim.
        if source != "environment" and after is not None and not retired and not kept_off:
            predicted = _in_force(name, getattr(after, name))
            # Setting the built-in number is a change: it then limits remembered sessions too.
            newly_set = (getattr(after, name) is None) != (getattr(settings, name) is None)
            if predicted != current or newly_set:
                row.restart_needed = True
                if secret:
                    row.pending_change = True
                else:
                    row.pending_value = _render(predicted)
        rows.append(row)
    return SettingsReport(dotenv=state, invalid_fields=invalid, rows=sorted(rows, key=lambda row: not row.secret))


def settings_in_force(settings: Settings, env: Mapping[str, str], dotenv_path: Path) -> list[SettingRow]:
    return settings_report(settings, env, dotenv_path).rows
