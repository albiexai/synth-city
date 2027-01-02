"""Harness checks for the providers of enabled members: binary, login, Agent Mail and the Codex login expiry.

In Dedicated mode the harnesses run as the agent user, so the checks read that user's home through the scope-home
context (``set_scope_home``). Providers whose paths do not follow it are unknown rather than reading the controller's
own home. A sub-result that would run a harness binary as the controller is unknown too, and so is one whose evidence
file exists but cannot be read: denied access proves neither a login nor a missing installation. The one exception is
a login verdict that needs no content, only that the file exists (``PRESENCE_ONLY_LOGINS``).
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import pwd
import shlex
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import AgentTeamPreset, AgentTeamSlot
from app.models.schemas import AgentMailInstallStatus
from app.services.installation.engine import NOT_MEASURABLE, CheckContext, Fix

from . import DATABASE_UNAVAILABLE, RECOMMENDED, MachineCheck, Reading, effective_agent_user, read_database

AGENT_HOME_PROVIDERS = frozenset({"claude-code", "codex-cli", "copilot-cli", "opencode-cli", "muse-cli",
                                  "antigravity-cli"})
FILE_AGENT_MAIL_PROVIDERS = frozenset({"claude-code", "muse-cli", "antigravity-cli"})  # readiness from files only
# #2880: the login verdict of these harnesses is only that the file exists, which search permission on its folders
# answers. The harness keeps the file for its owner alone (0600), so to ask for read access too would leave the check
# unknown on a Dedicated installation. It stays the rule for every check that reads content.
PRESENCE_ONLY_LOGINS = frozenset({"claude-code", "codex-cli"})
NOT_IN_SCOPE_CONTEXT = "agent home not readable through the scope context"
SCOPE_CONTEXT_FIX = Fix(kind="info", text="Reading this harness in the agent user's home is tracked in "
                                          "https://github.com/albiexai/synth-city/issues/2101")
CODEX_EXPIRY_WARNING = timedelta(days=7)


class AgentHomeUnavailable(Exception):
    """The agent user's home cannot be read; the evidence says why."""


async def _providers(session: AsyncSession) -> list[str]:
    return sorted(set((await session.scalars(
        select(AgentTeamSlot.provider).join(AgentTeamPreset, AgentTeamPreset.id == AgentTeamSlot.preset_id).where(
            AgentTeamPreset.autonomy_enabled.is_(True), AgentTeamSlot.enabled.is_(True)),
    )).all()))


def _agent_home(ctx: CheckContext) -> Path:
    agent = effective_agent_user(ctx)
    try:
        home = Path(pwd.getpwnam(agent).pw_dir)
    except KeyError:
        raise AgentHomeUnavailable("agent user not found") from None
    # Traverse only (#2613): the checks open known files and never list the home.
    if not os.access(home, os.X_OK):
        raise AgentHomeUnavailable("agent home not readable")
    return home


def _in_home(home: Path | None, read):
    """Run one synchronous read with the scope-home context set to ``home`` (Dedicated), then restore it."""
    from app.utils.path_utils import _scope_home, set_scope_home

    if home is None:
        return read()
    token = set_scope_home(home)
    try:
        return read()
    finally:
        _scope_home.reset(token)


def _unreadable(paths: list[Path], *, content: bool) -> str | None:
    """The name of the first evidence file whose folder cannot be searched or, when the verdict reads its ``content``,
    that exists but cannot be read. A missing file is not unreadable: it is evidence."""
    for path in paths:
        try:
            os.stat(path)
        except FileNotFoundError:
            continue
        except OSError:
            return path.name
        if content and not os.access(path, os.R_OK):
            return path.name
    return None


def _evidence_files(provider: str, check: str) -> list[Path]:
    """The files the ``login`` or ``agent_mail`` verdict for ``provider`` reads, in the current scope home."""
    from app.services import agent_mail_install_service as mail
    from app.services.providers.antigravity_cli import antigravity_onboarding_signal_path
    from app.utils.path_utils import get_claude_user_config_file, get_claude_user_settings_file

    if check == "login":
        if provider == "antigravity-cli":
            return [antigravity_onboarding_signal_path()]
        path = _login_file(provider)
        return [path] if path is not None else []
    if provider == "claude-code":
        return [get_claude_user_settings_file(), get_claude_user_config_file()]
    if provider == "muse-cli":
        return [mail.muse_settings_path()]
    if provider == "antigravity-cli":
        return [mail.antigravity_mcp_config_path(), mail.antigravity_hooks_path()]
    return []


async def _unreadable_evidence(home: Path | None, provider: str, check: str) -> Reading | None:
    content = not (check == "login" and provider in PRESENCE_ONLY_LOGINS)
    name = await asyncio.to_thread(
        _in_home, home, lambda: _unreadable(_evidence_files(provider, check), content=content))
    if name is None:
        return None
    return Reading("unknown", "The harness's evidence in this home cannot be read",
                   {"file": name, "reason": "permission denied"},
                   Fix(kind="info", text="Check this harness as the user who owns the file."))


async def _per_provider(ctx: CheckContext, judge, *, providers: frozenset[str] | None = None,
                        selected: str | None = None) -> list[Reading]:
    """One reading per provider in use. In Dedicated mode ``judge`` runs with the agent's home and only for
    providers whose paths follow the scope-home context."""
    in_use = [selected] if selected is not None else cast(list[str] | None, await read_database(ctx, _providers))
    if in_use is None:
        return [Reading("unknown", DATABASE_UNAVAILABLE)]
    dedicated = ctx.layout.layout.mode == "dedicated"
    home = None
    if dedicated:
        try:
            home = await asyncio.to_thread(_agent_home, ctx)
        except AgentHomeUnavailable as exc:
            return [Reading("unknown", "The agent user's home could not be read", {"reason": str(exc)},
                            subject=f"provider:{provider}") for provider in in_use
                    if providers is None or provider in providers]
    readings = []
    for provider in in_use:
        if providers is not None and provider not in providers:
            continue
        subject = f"provider:{provider}"
        if dedicated and provider not in AGENT_HOME_PROVIDERS:
            readings.append(Reading("unknown", "This harness cannot be read in the agent user's home yet",
                                    {"reason": NOT_IN_SCOPE_CONTEXT, "observation": NOT_MEASURABLE},
                                    SCOPE_CONTEXT_FIX, subject))
            continue
        try:
            reading = await judge(provider, home)
        except Exception as exc:  # one provider's malformed evidence must not erase the other providers' readings
            reading = Reading("unknown", "This harness's evidence could not be read", {"reason": type(exc).__name__})
        readings.append(Reading(reading.state, reading.summary, reading.evidence, reading.fix, subject))
    return readings


async def _binary(ctx: CheckContext, *, selected: str | None = None) -> list[Reading]:
    from app.services.providers import get_provider

    async def judge(provider: str, home: Path | None) -> Reading:
        if home is not None:
            return Reading("unknown", "The harness version cannot be read from the controller",
                           {"reason": "requires running as the agent user", "observation": NOT_MEASURABLE})
        status = await asyncio.to_thread(get_provider(provider).get_status)
        if not status.get("installed"):
            return Reading("fail", "The harness is not installed", {"binary": str(status.get("binary_name"))},
                           Fix(kind="info", text=f"Install {status.get('display_name') or provider}."))
        return Reading("pass", "The harness is installed", {"version": str(status.get("version") or "unknown")})
    return await _per_provider(ctx, judge, selected=selected)


def _login_file(provider: str) -> Path | None:
    from app.services.providers.codex_cli import get_codex_home
    from app.utils.path_utils import get_user_home

    if provider == "claude-code":
        return get_user_home() / ".claude" / ".credentials.json"
    if provider == "codex-cli":
        return get_codex_home() / "auth.json"
    return None


async def _login(ctx: CheckContext, *, selected: str | None = None) -> list[Reading]:
    from app.services.providers.antigravity_cli import antigravity_onboarding_state

    async def judge(provider: str, home: Path | None) -> Reading:
        if (unreadable := await _unreadable_evidence(home, provider, "login")) is not None:
            return unreadable
        if provider == "antigravity-cli":
            complete = await asyncio.to_thread(_in_home, home, antigravity_onboarding_state)
            if complete is None:
                return Reading("unknown", "The Antigravity onboarding signal could not be read",
                               {"reason": "onboarding signal could not be read"})
            if complete:
                return Reading("pass", "Antigravity onboarding is complete")
            return Reading("fail", "Antigravity onboarding is not complete",
                           fix=Fix(kind="info", text="Run agy once as the agent user and finish onboarding."))
        path = await asyncio.to_thread(_in_home, home, lambda: _login_file(provider))
        if path is None:
            return Reading("unknown", "Login detection is not available for this harness",
                           {"observation": NOT_MEASURABLE})
        if await asyncio.to_thread(path.is_file):
            return Reading("pass", "A harness login is present", {"file": path.name})
        return Reading("unknown", "No harness login file was found; the login may use another method",
                       {"file": path.name, "observation": NOT_MEASURABLE},
                       Fix(kind="info", text="Log in to the harness as the agent user."))
    return await _per_provider(ctx, judge, selected=selected)


def _claude_agent_mail() -> SimpleNamespace:
    from app.services import agent_mail_install_service as mail

    installed = mail._installed_mail_hooks()
    current = {event for event, slug in mail.MAIL_HOOK_EVENTS.items()
               if any(mail._hook_is_current(hook, event, slug) for hook in installed)}
    server = asyncio.run(mail.mcp_service.get_server(mail.MCP_SERVER_NAME, "user"))
    return SimpleNamespace(claude_code_mcp_installed=server is not None,
                           claude_code_hooks_missing=[event for event in mail.MAIL_HOOK_EVENTS if event not in current])


class MalformedSettings(ValueError):
    """A setting was read but does not have the shape its reader requires."""


def _read_settings(path: Path) -> dict:
    """One read of a JSON settings file: a missing file is an empty document; a failed read or parse raises
    ``ValueError``."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"could not read {path.name}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"{path.name} is not a JSON object")
    return document


def _claude_file_agent_mail() -> SimpleNamespace:
    """Claude Code readiness from one read of its settings and its user config, the files the shared readers use."""
    from app.services import agent_mail_install_service as mail
    from app.utils.path_utils import get_claude_user_config_file, get_claude_user_settings_file

    settings = _read_settings(get_claude_user_settings_file())
    config = _read_settings(get_claude_user_config_file())
    hooks = [hook for hook in mail.hook_service._iter_hooks_from_settings(settings.get("hooks", {}), "user")
             if hook.type == "command" and hook.command
             and (mail._HOOK_URL_MARKER in hook.command or mail._managed_question_command(hook.command))]
    current = {event for event, slug in mail.MAIL_HOOK_EVENTS.items()
               if any(mail._hook_is_current(hook, event, slug) for hook in hooks)}
    servers, _scoped = mail.mcp_service._user_mcp_locations(config, None)
    entry = servers.get(mail.MCP_SERVER_NAME)
    if entry is not None:
        try:  # the validation get_server applies to the same entry
            mail.mcp_service._create_mcp_server(mail.MCP_SERVER_NAME, entry, "user")
        except (AttributeError, TypeError, ValueError):
            raise MalformedSettings("the Agent Mail MCP entry is malformed") from None
    return SimpleNamespace(claude_code_mcp_installed=entry is not None,
                           claude_code_hooks_missing=[event for event in mail.MAIL_HOOK_EVENTS if event not in current])


def _file_agent_mail(provider: str) -> SimpleNamespace:
    """Muse and Antigravity readiness from their configuration files alone; whether the binary is installed is
    ``harness.binary``'s result. Each file is read once and the verdict comes from what was read, so a read that fails
    raises ``ValueError`` instead of looking like a missing installation; a missing file is an empty document."""
    from app.services import agent_mail_install_service as mail

    if provider == "muse-cli":
        settings = mail._load_muse_settings()
        entry = settings.get("mcpServers", {}).get(mail.MCP_SERVER_NAME)
        hooks = settings.get("hooks", {})
        installed = [event for event, slug in mail.MUSE_MAIL_HOOK_EVENTS.items()
                     if any(mail._muse_hook_group_is_current(group, slug) for group in hooks.get(event, []) or [])]
        return SimpleNamespace(muse_cli_available=True,
                               muse_mcp_installed=isinstance(entry, dict) and mail.shim_path() in entry.get("args", []),
                               muse_hooks_missing=[event for event in mail.MUSE_MAIL_HOOK_EVENTS if event not in installed])
    servers = mail._load_antigravity_mcp().get("mcpServers", {})
    hooks = mail._load_antigravity_hooks()
    installed = [event for event in mail.ANTIGRAVITY_MAIL_HOOKS
                 if mail._antigravity_has_ours(event, mail._antigravity_event_entries(hooks, event))]
    return SimpleNamespace(antigravity_cli_available=True,
                           antigravity_mcp_installed=any(mail._is_our_antigravity_entry(servers.get(key))
                                                         for key in mail._ANTIGRAVITY_MCP_KEYS),
                           antigravity_hooks_missing=[event for event in mail.ANTIGRAVITY_MAIL_HOOKS
                                                      if event not in installed])


def _agent_mail_fix(ctx: CheckContext, provider: str) -> Fix:
    from app.services.agent_mail_install_service import synth_city_base_url

    layout = ctx.layout.layout
    if layout.mode == "dedicated":
        script = layout.install_root / "scripts" / "synth-city"
        return Fix(kind="command", text=(
            f"sudo -u {shlex.quote(effective_agent_user(ctx))} -H {shlex.quote(str(script))} agent-mail apply "
            f"{shlex.quote(provider)} --url {shlex.quote(synth_city_base_url())}"))
    return Fix(kind="info", text=f"Agent Mail → Set up {provider}")


async def _agent_mail(ctx: CheckContext, *, selected: str | None = None) -> list[Reading]:
    from app.services.agent_mail_install_service import get_install_status
    from app.services.provider_readiness_service import agent_mail_ready_reason

    shared: list[AgentMailInstallStatus] = []  # every other provider shares one install status read

    async def judge(provider: str, home: Path | None) -> Reading:
        if home is not None and provider not in FILE_AGENT_MAIL_PROVIDERS:
            return Reading("unknown", "Agent Mail readiness for this harness runs it as the controller",
                           {"reason": "requires running as the agent user", "observation": NOT_MEASURABLE},
                           _agent_mail_fix(ctx, provider))
        if (unreadable := await _unreadable_evidence(home, provider, "agent_mail")) is not None:
            return unreadable
        status: SimpleNamespace | AgentMailInstallStatus
        if provider == "claude-code" and home is None:
            status = await asyncio.to_thread(_claude_agent_mail)
        elif home is not None:
            read = _claude_file_agent_mail if provider == "claude-code" else lambda: _file_agent_mail(provider)
            try:
                status = await asyncio.to_thread(_in_home, home, read)
            except MalformedSettings:  # the reason never repeats the entry, which may hold secrets
                return Reading("unknown", "The harness's Agent Mail MCP entry is malformed",
                               {"reason": "MCP entry is malformed"})
            except ValueError:  # the settings exist but could not be read or understood: no verdict either way
                return Reading("unknown", "The harness's Agent Mail settings could not be read",
                               {"reason": "settings could not be read"})
        elif selected == "codex-cli":
            from app.services import agent_mail_install_service as mail
            installed = mail.installed_codex_hooks()
            executor = mail._codex_executor()
            if executor is None:
                return Reading("fail", "Codex is not installed")
            result = await asyncio.to_thread(executor.execute, "mcp", ["get", mail.MCP_SERVER_NAME, "--json"], timeout=5)
            if result.exit_code != 0:
                return Reading("unknown", "Codex Agent Mail could not be observed")
            entry = json.loads(result.stdout)
            expected = mail.codex_mail_launch()[1]
            transport = entry["transport"]
            present = (all(entry[key] == expected[key] for key in ("enabled", "enabled_tools", "disabled_tools")) and
                       all(transport[key] == expected["transport"][key] for key in ("type", "command", "args", "env")))
            status = SimpleNamespace(codex_cli_available=True,
                                     codex_mcp_installed=present,
                                     codex_hooks_missing=[event for event in mail.CODEX_MAIL_HOOK_EVENTS
                                                          if event not in installed])
        else:
            if not shared:
                shared.append(await asyncio.to_thread(asyncio.run, get_install_status()))
            status = shared[0]
        reason = await asyncio.to_thread(_in_home, home, lambda: agent_mail_ready_reason(provider, status))
        if reason is not None:
            return Reading("fail", "Agent Mail is not ready for this harness", {"reason": reason},
                           _agent_mail_fix(ctx, provider))
        return Reading("pass", "Agent Mail is installed and its hooks are current")
    return await _per_provider(ctx, judge, selected=selected)


def _codex_expiry() -> tuple[datetime, bool] | None:
    """Access-token expiry and refresh-token availability, or ``None`` for an API key login."""
    from app.services.providers.codex_cli import get_codex_home

    document = json.loads((get_codex_home() / "auth.json").read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError("auth.json is not an object")
    tokens = document.get("tokens")
    token = tokens.get("access_token") if isinstance(tokens, dict) else None
    if not (isinstance(token, str) and token):
        api_key = document.get("OPENAI_API_KEY")
        if isinstance(api_key, str) and api_key:
            return None
        raise ValueError("no recognised Codex login")  # affirmative evidence only: unknown, never pass
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    expiry = claims["exp"]
    if isinstance(expiry, bool) or not isinstance(expiry, (int, float)):
        raise ValueError("invalid access-token expiry")
    refresh = tokens.get("refresh_token")
    return datetime.fromtimestamp(expiry, UTC), isinstance(refresh, str) and bool(refresh.strip())


async def _codex_login_expiry(ctx: CheckContext, *, selected: str | None = None) -> list[Reading]:
    async def judge(provider: str, home: Path | None) -> Reading:
        try:
            login = await asyncio.to_thread(_in_home, home, _codex_expiry)
        except FileNotFoundError:
            return Reading("unknown", "No Codex login was found")
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            return Reading("unknown", "The Codex login could not be read")
        if login is None:
            return Reading("pass", "Codex uses an API key login, which does not expire")
        expires, can_refresh = login
        evidence = {"expires_at": expires.date().isoformat()}
        fix = Fix(kind="info", text="Log in to Codex again as the agent user: codex login")
        if expires <= ctx.now:
            if can_refresh:
                return Reading("warn", "The Codex access token has expired and a refresh token is present", evidence, fix)
            return Reading("fail", "The Codex login has expired", evidence, fix)
        if expires - ctx.now < CODEX_EXPIRY_WARNING:
            return Reading("warn", "The Codex login expires within 7 days", evidence, fix)
        return Reading("pass", "The Codex login is valid", evidence)
    return await _per_provider(ctx, judge, providers=frozenset({"codex-cli"}), selected=selected)


async def selected_harness_readings(ctx: CheckContext, provider: str) -> dict[str, Reading]:
    """Observe the requested harness even before a team or an enabled member exists."""
    probes = {"binary": _binary, "login": _login, "agent_mail": _agent_mail}
    if provider == "codex-cli":
        probes["codex_login_expiry"] = _codex_login_expiry
    return {name: (await probe(ctx, selected=provider))[0] for name, probe in probes.items()}


AGENT = frozenset({"mode", "agent_user"})
CHECKS = (
    MachineCheck("harness.binary", _binary, AGENT),
    MachineCheck("harness.login", _login, AGENT),
    MachineCheck("harness.agent_mail", _agent_mail, AGENT | {"install_root"}),
    MachineCheck("harness.codex_login_expiry", _codex_login_expiry, AGENT, required_modes=RECOMMENDED),
)
