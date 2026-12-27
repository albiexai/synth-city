"""Verify credential storage and report exposures without printing their values."""
from __future__ import annotations

import asyncio
import os
import pwd
import re
import shlex
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path

from dotenv.parser import parse_stream

from app.config import SLACK_SETTINGS
from app.services.installation.engine import CheckContext, Fix, Severity

from . import DEDICATED, MachineCheck, Reading, read_command, resolve_tmux_socket
from .multi_user import oauth_settings_present

SECRET_VALUE_SETTINGS = (
    "operator_token", "github_token", "github_oauth_client_secret", "slack_app_token", "slack_bot_token",
)
KNOWN_SECRET_NAMES = (
    "OPERATOR_TOKEN", "GITHUB_TOKEN", "GH_TOKEN", "GITHUB_OAUTH_CLIENT_SECRET", "SLACK_APP_TOKEN", "SLACK_BOT_TOKEN",
)
DOTENV = Path(".env")
TMUX_SESSION_TIMEOUT_SECONDS = 20
_VARIABLE = r"[A-Za-z_][A-Za-z0-9_]*"
_SESSION_ID = re.compile(r"\$[0-9]+")
_SESSION_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_ENV_LAYOUT_FIELDS = {"layout", "mode", "install_root", "tmux_command"}
_SHELL_ENTRY = re.compile(
    rf'(?:(?P<name>{_VARIABLE})="(?P<value>(?:[^"\\]|\\["\\$\x60])*)"; export (?P=name);'
    rf'|unset {_VARIABLE};)(?:\n|\Z)',
)


def env_credential_hits(
    environments: Mapping[str, Mapping[str, str]], secret_values: Sequence[str],
) -> list[tuple[str, str]]:
    eligible = {value for value in secret_values if len(value) >= 16}
    return sorted(
        (environment, name)
        for environment, variables in environments.items()
        for name, value in variables.items()
        if (value and name.upper() in KNOWN_SECRET_NAMES) or value in eligible
    )


def _controller_environment() -> dict[str, str]:
    return dict(os.environ)


def _decode_tmux_environment(raw: str | None) -> tuple[dict[str, str], bool]:
    if raw is None:
        return {}, False
    variables = {}
    offset = 0
    while offset < len(raw):
        entry = _SHELL_ENTRY.match(raw, offset)
        if entry is None:
            return variables, False
        if entry["name"] is not None:
            variables[entry["name"]] = re.sub(r'\\(["\\$\x60])', r"\1", entry["value"])
        offset = entry.end()
    return variables, True


async def _tmux_environments(
    command: tuple[str, ...],
) -> tuple[list[tuple[str, dict[str, str], bool]], dict[str, str], bool]:
    global_env, hidden_global, sessions = await asyncio.gather(
        read_command(*command, "show-environment", "-gs"),
        read_command(*command, "show-environment", "-ghs"),
        read_command(*command, "list-sessions", "-F", "#{session_id}\t#{session_name}"),
    )
    environments = [("tmux:global", *_decode_tmux_environment(raw)) for raw in (global_env, hidden_global)]
    names = {}
    if sessions is None:
        return environments, names, False
    complete = True
    for row in sessions.splitlines():
        session_id, separator, name = row.partition("\t")
        if not separator or not _SESSION_ID.fullmatch(session_id) or session_id in names:
            complete = False
            continue
        names[session_id] = name
    # Leave room to report exposures found before a slow or unavailable session.
    try:
        async with asyncio.timeout(TMUX_SESSION_TIMEOUT_SECONDS):
            for session_id in names:
                reads = await asyncio.gather(
                    read_command(*command, "show-environment", "-s", "-t", session_id),
                    read_command(*command, "show-environment", "-hs", "-t", session_id),
                )
                environments.extend((session_id, *_decode_tmux_environment(raw)) for raw in reads)
    except TimeoutError:
        complete = False
    return environments, names, complete


def _contains_secret(value: str, secrets: Sequence[str]) -> bool:
    return any(secret and secret in value for secret in secrets)


def _credential_reading(
    environment: str, name: str | None, variables: list[str], sensitive: Sequence[str],
    command: tuple[str, ...] | None,
) -> Reading:
    safe = [variable for variable in variables
            if re.fullmatch(_VARIABLE, variable) and not _contains_secret(variable, sensitive)]
    joined = ", ".join(safe)
    evidence = {"variables": joined if joined and not _contains_secret(joined, sensitive) else "withheld"}
    if len(safe) < len(variables):
        evidence["additional_variables"] = "withheld"
    if environment == "controller":
        text = "Remove the listed variables from the controller environment, then rotate the affected credentials."
        if any(variable.lower() in SLACK_SETTINGS for variable in variables):
            evidence["slack"] = "off"
            text += (" Slack is off while one of its tokens is exported. Keep both tokens only in backend/.env,"
                     " and restart the controller.")
        return Reading(
            "fail", "Credential detected in the controller environment", evidence, Fix(kind="info", text=text),
            subject=None if _contains_secret("controller", sensitive) else "controller",
        )

    visible_name = name if name and _SESSION_NAME.fullmatch(name) and not _contains_secret(name, sensitive) else None
    subject = ("tmux:global" if name is None else f"tmux:{visible_name or environment}")
    if subject == "tmux:global" and name is not None:
        subject = f"tmux:{environment}"
    if _contains_secret(subject, sensitive):
        subject = None
    target = ["-g"] if name is None else ["-t", environment]
    fix = Fix(kind="info", text="Unset the exposed tmux variables, then rotate the affected credentials.")
    if safe and command is not None:
        lines = [shlex.join([*command, "set-environment", "-u", *target, variable]) for variable in safe]
        if len(safe) < len(variables):
            lines.append("Remove the additional variable names withheld from this report.")
        lines.append("Then rotate the affected credentials.")
        rendered = "\n".join(lines)
        if not _contains_secret(rendered, sensitive):
            fix = Fix(kind="command", text=rendered)
    return Reading("fail", "Credential detected in a tmux environment", evidence, fix, subject)


def _half_set_slack(ctx: CheckContext) -> list[Reading]:
    present = [name.upper() for name in SLACK_SETTINGS if getattr(ctx.settings, name).strip()]
    if len(present) != 1:
        return []
    [missing] = {name.upper() for name in SLACK_SETTINGS} - set(present)
    return [Reading(
        "warn", "Slack is off: only one of its two tokens is set", {"missing": missing},
        Fix(kind="info", text=f"Set {missing} in backend/.env, or remove {present[0]} from it. Then restart the controller."),
        "slack",
    )]


async def _credentials(ctx: CheckContext) -> list[Reading]:
    if ctx.settings.test_instance:
        return []
    exposures = await _exposures(ctx)
    return [*([exposures] if isinstance(exposures, Reading) else exposures), *_half_set_slack(ctx)]


async def _exposures(ctx: CheckContext) -> Reading | list[Reading]:
    if any(error.partition(":")[0] in _ENV_LAYOUT_FIELDS for error in ctx.layout.errors):
        return Reading("unknown", "Credential matching needs valid layout information")
    configured = tuple(getattr(ctx.settings, name) for name in SECRET_VALUE_SETTINGS)
    command = await resolve_tmux_socket(ctx)
    environments, names, complete = await _tmux_environments(command) if command else ([], {}, False)
    environments.append(("controller", _controller_environment(), True))
    hits: dict[str, set[str]] = {}
    sensitive_values = set(configured)
    for environment, variables, readable in environments:
        complete = complete and readable
        matches = env_credential_hits({environment: variables}, configured if ctx.dotenv_readable else ())
        for _, name in matches:
            hits.setdefault(environment, set()).add(name)
            sensitive_values.add(variables[name])
    # config.py took these out of the environment at the start.
    if ctx.settings.exported_slack_names:
        hits.setdefault("controller", set()).update(ctx.settings.exported_slack_names)
    if hits:
        sensitive = tuple(sensitive_values)
        if command and any(_contains_secret(part, sensitive) for part in (*ctx.layout.layout.tmux_command, *command)):
            command = None
        return [_credential_reading(environment, names.get(environment), sorted(variables), sensitive, command)
                for environment, variables in hits.items()]
    if not complete or not ctx.dotenv_readable:
        return Reading("unknown", "Credential matching did not cover every required source")
    return Reading("pass", "No configured credentials were found in the controller or tmux environments")


def _settings_file_absent() -> bool:
    try:
        os.lstat(DOTENV)
    except FileNotFoundError:
        return True
    return False


def _inspect_operator_file(ctx: CheckContext) -> Reading:
    if _settings_file_absent():
        return Reading("pass", "There is no backend settings file, and so no emergency key in it")
    if not ctx.dotenv_readable:
        return Reading("unknown", "The backend settings file could not be read")
    fd = os.open(DOTENV, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return Reading("unknown", "The backend settings file is not a regular file")
        with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as file:
            present = False
            for binding in parse_stream(file):
                if binding.error:
                    return Reading("unknown", "The backend settings file could not be parsed")
                if (binding.key or "").upper() == "OPERATOR_TOKEN":
                    # The file still holds a key that a later empty line follows.
                    present = present or bool(binding.value)
    finally:
        os.close(fd)

    owner = pwd.getpwnam(ctx.layout.layout.controller_user).pw_uid
    mode = stat.S_IMODE(info.st_mode)
    evidence = {"owner_uid": str(info.st_uid), "mode": oct(mode), "key_present": str(present).lower()}
    if not present:
        return Reading("pass", "The backend settings file has no emergency key", evidence)
    if info.st_uid != owner or mode != 0o600:
        return Reading(
            "fail", "Backend settings file ownership or mode is unsafe", evidence,
            Fix(kind="info", text="Set the backend settings file owner to the controller account and its mode to 0600."),
        )
    return Reading("pass", "The operator key is stored in a controller-owned settings file", evidence)


async def _operator_key_file(ctx: CheckContext) -> Reading:
    try:
        return await asyncio.to_thread(_inspect_operator_file, ctx)
    except (OSError, UnicodeError, KeyError):
        return Reading("unknown", "The backend settings file ownership or contents could not be read")


class _OperatorKeyCheck(MachineCheck):
    def severity(self, ctx: CheckContext) -> Severity:
        if oauth_settings_present(ctx.settings):
            return "required"
        return super().severity(ctx)


async def _operator_key_present(ctx: CheckContext) -> Reading:
    if ctx.settings.operator_token.strip():
        return Reading("pass", "An operator key is configured")
    return Reading("pass", "No emergency key. Local sign-in is the way back in.")


CHECKS = (
    MachineCheck("secrets.operator_key_file", _operator_key_file, frozenset({"mode", "controller_user"}),
                 required_modes=DEDICATED),
    MachineCheck("secrets.env_credentials", _credentials),
    _OperatorKeyCheck("users.operator_key_present", _operator_key_present, frozenset({"mode"}),
                      required_modes=DEDICATED),
)
