"""Health checks for factory users, Team Directors and sign-in."""
from __future__ import annotations

import asyncio

import httpx
from sqlalchemy import func, or_, select

from app.config import Settings
from app.models.database import AgentTeamPreset, FactoryUser, TeamDirector
from app.services.github_offline import github_http_client
from app.services.installation.engine import CheckContext, Fix
from app.services.user_sessions import missing_signin_settings, unusable_github_settings

from . import DATABASE_UNAVAILABLE, RECOMMENDED, MachineCheck, Reading

_SIGNIN_SETTING_LABELS = {
    "github_oauth_client_id": "OAuth client ID",
    "github_oauth_client_secret": "OAuth secret",
    "operator_token": "operator key",
    "synth_city_public_url": "public URL",
    "mail_capability_tokens_required": "Mail capability tokens",
}


async def _not_available(ctx: CheckContext) -> Reading:
    return Reading("unknown", "available after multi-user step 1/2")


async def _first_admin(ctx: CheckContext) -> Reading:
    if ctx.session_factory is None:
        return await _not_available(ctx)

    statement = select(func.count()).select_from(FactoryUser).where(
        FactoryUser.is_bootstrap.is_(True),
        FactoryUser.removed_at.is_(None),
        FactoryUser.role == "admin",
    )
    async with asyncio.timeout(10), ctx.session_factory() as session:
        count = (await session.execute(statement)).scalar_one()

    if count == 1:
        return Reading("pass", "One active bootstrap admin exists")
    return Reading("fail", "Expected one active bootstrap admin", {"count": str(count)})


async def _every_team_has_director(ctx: CheckContext) -> Reading | list[Reading]:
    if ctx.session_factory is None:
        return await _not_available(ctx)

    director_exists = select(TeamDirector.preset_id).where(
        TeamDirector.preset_id == AgentTeamPreset.id,
    ).exists()
    statement = select(AgentTeamPreset.id, director_exists).order_by(AgentTeamPreset.id)
    async with asyncio.timeout(10), ctx.session_factory() as session:
        presets = (await session.execute(statement)).all()

    return [
        Reading("pass", "The team has a Director", subject=f"preset:{preset_id}") if has_director
        else Reading("fail", "The team has no Director", subject=f"preset:{preset_id}")
        for preset_id, has_director in presets
    ]


def oauth_settings_present(config: Settings) -> bool:
    return bool(
        config.github_oauth_client_id
        or config.github_oauth_client_secret
        or config.github_device_flow_enabled
        or config.github_oauth_base_url != Settings.model_fields["github_oauth_base_url"].default
    )


async def _device_flow_check(config: Settings) -> Reading:
    unknown = Reading("unknown", "GitHub device flow could not be verified", {"state": "on"})
    try:
        async with asyncio.timeout(10), github_http_client(config.github_oauth_base_url, config) as client:
            response = await client.post(
                "/login/device/code", data={"client_id": config.github_oauth_client_id},
                headers={"Accept": "application/json"},
            )
        if not response.is_client_error:
            response.raise_for_status()
        payload = response.json()
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL, ValueError):
        return unknown

    if not isinstance(payload, dict):
        return unknown
    if payload.get("error") == "device_flow_disabled":
        return Reading(
            "fail", "GitHub device flow is disabled for this OAuth App", {"state": "on"},
            Fix(kind="info", text="In the GitHub OAuth App settings, select Enable Device Flow."),
        )
    if response.is_success and "error" not in payload and all(
        isinstance(payload.get(field), str) and payload[field].strip() for field in ("device_code", "user_code")
    ):
        return Reading("pass", "Sign-in is on and GitHub device flow is enabled", {"state": "on"})
    return unknown


async def _github_signin(config: Settings) -> Reading:
    """With required sign-in: can a person sign in with GitHub?"""
    if not oauth_settings_present(config):
        return Reading(
            "pass", "GitHub sign-in is not set up. Local sign-in works on this computer.", {"state": "off"},
        )
    unusable = unusable_github_settings(config)
    if unusable:
        labels = ", ".join(_SIGNIN_SETTING_LABELS[name] for name in unusable)
        return Reading("warn", f"GitHub sign-in is not available. Missing or not usable: {labels}", {"state": "off"})
    if config.github_device_flow_enabled:
        return await _device_flow_check(config)
    return Reading("pass", "GitHub sign-in is available", {"state": "on"})


async def _signin_configured(ctx: CheckContext) -> Reading:
    if ctx.settings.signin_required:
        return await _github_signin(ctx.settings)
    if not oauth_settings_present(ctx.settings):
        return Reading("pass", "Sign-in is off", {"state": "off"})

    missing = missing_signin_settings(ctx.settings)
    if missing:
        labels = ", ".join(_SIGNIN_SETTING_LABELS[name] for name in missing)
        return Reading("fail", f"Sign-in is off. Missing: {labels}", {"state": "off"})

    if ctx.settings.github_device_flow_enabled:
        return await _device_flow_check(ctx.settings)
    return Reading("pass", "Sign-in is on", {"state": "on"})


async def _signin_allowlist(ctx: CheckContext) -> Reading | list[Reading]:
    if unusable_github_settings(ctx.settings):
        return [] if ctx.settings.signin_required else Reading("pass", "Sign-in is off")
    if ctx.session_factory is None:
        return Reading("unknown", DATABASE_UNAVAILABLE)

    admitted = select(FactoryUser.id).where(
        FactoryUser.removed_at.is_(None),
        # Users added before sign-in was enabled can pin their ID on first login.
        or_(FactoryUser.github_user_id.is_not(None), FactoryUser.github_login != ""),
    ).exists()
    async with asyncio.timeout(10), ctx.session_factory() as session:
        has_admitted_user = await session.scalar(select(admitted))

    if has_admitted_user:
        return Reading("pass", "At least one GitHub account is allowed to sign in")
    way_in = (
        "Use local sign-in on this computer and add a GitHub user." if ctx.settings.signin_required
        else "Use the operator key to claim the bootstrap account or add a GitHub user."
    )
    return Reading(
        "fail", "Sign-in is on but no GitHub account can sign in", fix=Fix(kind="info", text=way_in),
    )


CHECKS = (
    MachineCheck("users.first_admin", _first_admin, required_modes=RECOMMENDED),
    MachineCheck("users.every_team_has_director", _every_team_has_director, required_modes=RECOMMENDED),
    MachineCheck("signin.configured", _signin_configured, required_modes=RECOMMENDED),
    MachineCheck("signin.allowlist", _signin_allowlist, required_modes=RECOMMENDED),
)
