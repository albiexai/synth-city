"""Authority for reads when user sign-in is configured."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal, cast

from fastapi import Depends, Header, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import HTTPConnection
from starlette.routing import Route

from app.api.v1.deps import (
    mail_session, operator_write_context, require_mail_session_or_operator, require_operator,
)
from app.api.v1.route_authority import ROUTE_AUTHORITY, TargetKind
from app.config import settings
from app.database import get_db
from app.models.database import AgentTeamPreset, MailAgentSession
from app.services.principal import Principal, resolve_principal, validate_supplied_operator_key
from app.services.supervisor_caller import SESSION_HEADER, resolve_supervisor_caller, supervisor_header_gate
from app.services.supervisor_ownership import is_active_team_director
from app.services.team_targets import team_for_route
from app.services.user_sessions import USER_SESSION_HEADER, signin_enabled

ReadAuthority = Literal["public", "user", "admin", "admin_or_team_director", "agent_or_user", "ticket"]


@dataclass(frozen=True)
class ActorReadIdentity:
    actor_id: int
    team_ids: frozenset[int]


ReadIdentity = Principal | MailAgentSession | ActorReadIdentity | Literal["emergency_key"]

# Each shim read either has an existing subject check, filters its collection
# in the handler, or names a resource whose team can be checked here. The
# approval history is no shim read. It is here for the same team check.
_SHIM_READ_TARGETS: dict[str, tuple[tuple[TargetKind, str], ...]] = {
    "/agent-bridge/token": (("pane", "target"),),
    "/agent-mail/agent/inbox": (),
    "/agent-mail/messages/{message_id}/thread": (),
    "/agent-mail/team": (),
    "/agent-teams/campaign-design-reviews": (),
    "/agent-teams/github-pull-summaries/{scope_id}/{pull_number}": (("scope", "scope_id"),),
    "/agent-teams/github-scopes/{scope_id}/coordination-request": (("scope", "scope_id"),),
    "/agent-teams/github-work-items/{item_id}/approval-requests": (("work_item", "item_id"),),
    "/agent-teams/github-work-items/{item_id}/leader-recovery/release-workspace/context": (("work_item", "item_id"),),
    "/agent-teams/github-work-items/{item_id}/remaining-work-context": (("work_item", "item_id"),),
    "/agent-teams/github-work-items/{item_id}/review-binding": (("work_item", "item_id"),),
    "/agent-teams/github-work-items/{item_id}/scope-revisions": (("work_item", "item_id"),),
    "/agent-teams/presets": (),
    "/agent-teams/presets/{preset_id}/github-work-items": (("preset", "preset_id"),),
    "/agent-teams/presets/{preset_id}/human-actions": (("preset", "preset_id"),),
    "/agent-teams/presets/{preset_id}/summary": (("preset", "preset_id"),),
}

_DIRECTOR_READ_TARGETS: dict[str, tuple[tuple[TargetKind, str], ...]] = {
    "/agent-teams/github-scopes/{scope_id}/workspaces/readiness": (("scope", "scope_id"),),
    "/agent-teams/presets/{preset_id}/supervisor": (("preset", "preset_id"),),
    # S3c part B: the two redacted projections a Supervisor reads (#2442).
    "/agent-teams/presets/{preset_id}/supervisor-view/workspaces": (("preset", "preset_id"),),
    "/agent-teams/presets/{preset_id}/work-items/{item_id}/supervisor-view/acceptance": (
        ("preset", "preset_id"), ("work_item", "item_id")),
}

# S3c: what a managed Supervisor may read, only for the teams it acts for. A target names the resource whose team
# must be one of them; a "filter" list is filtered to those teams in its handler, before pagination.
_PRESET: tuple[tuple[TargetKind, str], ...] = (("preset", "preset_id"),)
_SCOPE: tuple[tuple[TargetKind, str], ...] = (("scope", "scope_id"),)
_WORK_ITEM: tuple[tuple[TargetKind, str], ...] = (("work_item", "item_id"),)
_CAMPAIGN: tuple[tuple[TargetKind, str], ...] = (("campaign", "campaign_id"),)
_SUPERVISOR_LIST_FILTERS: tuple[tuple[str, TargetKind], ...] = (
    ("team_id", "preset"), ("scope_id", "scope"), ("campaign_id", "campaign"), ("owner_slot_id", "slot"),
)
SUPERVISOR_READS: dict[tuple[str, str], tuple[tuple[TargetKind, str], ...] | Literal["filter"]] = {
    ("GET", settings.api_v1_prefix + path): targets
    for path, targets in (
        ("/agent-teams/presets/{preset_id}", _PRESET),
        ("/agent-teams/presets/{preset_id}/activity", _PRESET),
        ("/agent-teams/presets/{preset_id}/directors", _PRESET),
        ("/agent-teams/presets/{preset_id}/github-scopes", _PRESET),
        ("/agent-teams/presets/{preset_id}/terminal-revisions", _PRESET),
        ("/agent-teams/presets/{preset_id}/supervisor", _PRESET),
        ("/agent-teams/presets/{preset_id}/supervisor-view/workspaces", _PRESET),
        ("/agent-teams/presets/{preset_id}/work-items/{item_id}/supervisor-view/acceptance",
         (("preset", "preset_id"), ("work_item", "item_id"))),
        ("/agent-teams/github-scopes/{scope_id}/coordination", _SCOPE),
        ("/agent-teams/github-scopes/{scope_id}/settings", _SCOPE),
        ("/factory/repositories/{scope_id}", _SCOPE),
        ("/agent-teams/github-work-items/{item_id}/progress", _WORK_ITEM),
        ("/agent-teams/github-work-items/{item_id}/approval-requests", _WORK_ITEM),
        ("/factory/work-items/{item_id}", _WORK_ITEM),
        ("/agent-teams/campaigns/{campaign_id}/asks", _CAMPAIGN),
        ("/agent-teams/campaigns/{campaign_id}/pace-summary", _CAMPAIGN),
        ("/factory/campaigns/{campaign_id}/snapshot", _CAMPAIGN),
        ("/factory/campaigns/{campaign_id}/health", _CAMPAIGN),
        ("/factory/campaigns/{campaign_id}/bottlenecks", _CAMPAIGN),
        ("/factory/campaigns/{campaign_id}/chain", _CAMPAIGN),
        ("/factory/work-items", "filter"),
        ("/factory/campaigns", "filter"),
    )
}

# Explicit inventory: adding a read requires deciding who can use it. The
# real-app test checks both coverage and exclusivity with ROUTE_AUTHORITY.
_V1_READS: dict[ReadAuthority, tuple[str, ...]] = {
    "public": (
        "/mcp/auth/callback",
    ),
    "user": (
        "/agent-bridge/sessions",
        "/agent-bridge/sessions/{target}/preview",
        "/agent-teams/campaigns/{campaign_id}/asks",
        "/agent-teams/campaigns/{campaign_id}/pace-summary",
        "/agent-teams/github-recovery-gate/active",
        "/agent-teams/github-scopes/{scope_id}/coordination",
        "/agent-teams/github-scopes/{scope_id}/settings",
        "/agent-teams/github-work-items/{item_id}/progress",
        "/agent-teams/presets/{preset_id}",
        "/agent-teams/presets/{preset_id}/activity",
        "/agent-teams/presets/{preset_id}/directors",
        "/agent-teams/presets/{preset_id}/github-scopes",
        "/agent-teams/presets/{preset_id}/terminal-revisions",
        "/cc-bridge/sessions",
        "/cc-bridge/sessions/{target}/preview",
        "/factory/audit-events",
        "/factory/campaigns",
        "/factory/campaigns/{campaign_id}/bottlenecks",
        "/factory/campaigns/{campaign_id}/chain",
        "/factory/campaigns/{campaign_id}/health",
        "/factory/campaigns/{campaign_id}/snapshot",
        "/factory/campaigns/{campaign_id}/snapshot/versions/{version_id}",
        "/factory/metrics",
        "/factory/milestone-states",
        "/factory/overview",
        "/factory/repositories",
        "/factory/repositories/{scope_id}",
        "/factory/work-items",
        "/factory/work-items/{item_id}",
        "/health",
        "/health/findings",
        "/providers",
        "/providers/{provider_id}/operations",
        "/status",
        "/supervisor-sessions",
        "/supervisor-sessions/launch-options",
        "/supervisor-sessions/{session_id}",
        "/supervisor-sessions/{session_id}/attachments",
        "/users",
    ),
    "admin": (
        "/agent-mail/install/snippets",
        "/agent-mail/install/status",
        "/agent-mail/wake-attempts",
        "/agent-teams/configuration-observation",
        "/agent-teams/github-recovery-gate",
        "/agent-teams/github-scopes/{scope_id}/activation-readiness",
        "/agent-teams/github-scopes/{scope_id}/delivery-policy/history",
        "/agent-teams/github-scopes/{scope_id}/workspaces",
        "/agent-teams/presets/{preset_id}/work-items/{item_id}/accepted-source-imports",
        "/agent-teams/presets/{preset_id}/work-items/{item_id}/observation-pauses",
        "/agent-teams/presets/{preset_id}/work-settings",
        "/agents",
        "/agents/skills",
        "/agents/skills/registry",
        "/agents/skills/{location}/{name}",
        "/agents/skills/{location}/{name}/dependencies",
        "/agents/skills/{location}/{name}/files",
        "/agents/{scope}/{name}",
        "/backup/list",
        "/backup/{backup_id}",
        "/backup/{backup_id}/contents",
        "/backup/{backup_id}/download",
        "/backup/{backup_id}/manifest",
        "/backup/{backup_id}/plan",
        "/codex-config",
        "/codex-config/file",
        "/codex-config/files",
        "/codex-config/raw",
        "/commands",
        "/commands/{scope}/{path}",
        "/config",
        "/config/files",
        "/config/raw",
        "/config/resolved",
        "/config/scopes",
        "/config/settings/{scope}",
        "/context/active",
        "/context/{project_folder}/{session_id}",
        "/external/agent-mail/actors",
        "/external/agent-mail/actors/unowned-supervisors",
        "/factory/context-keys",
        "/factory/supervisor",
        "/harness-scope",
        "/health/memory-diagnostics",
        "/hooks",
        "/hooks/{event}",
        "/installation/checks",
        "/installation/connect-phone",
        "/installation/fixes/{action_id}",
        "/installation/settings",
        "/mcp/approval-settings",
        "/mcp/registry/search",
        "/mcp/registry/servers/{server_name}/versions",
        "/mcp/registry/servers/{server_name}/versions/{version}",
        "/mcp/servers",
        "/mcp/servers/{name}",
        "/mcp/servers/{name}/auth-status",
        "/memory/auto-memory",
        "/memory/file",
        "/memory/hierarchy",
        "/memory/imports",
        "/memory/rules",
        "/output-styles",
        "/output-styles/{scope}/{name}",
        "/permissions",
        "/permissions/scope/{scope}",
        "/plans",
        "/plans/search",
        "/plans/stats",
        "/plans/{filename}",
        "/plugins",
        "/plugins/available",
        "/plugins/marketplace/{marketplace_name}/plugin/{plugin_name}",
        "/plugins/marketplace/{name}/browse",
        "/plugins/marketplaces",
        "/plugins/updates",
        "/plugins/{name}",
        "/projects",
        "/projects/active",
        "/projects/browse",
        "/projects/{project_id}/config",
        "/providers/{provider_id}/capabilities",
        "/providers/{provider_id}/doctor",
        "/providers/{provider_id}/features",
        "/providers/{provider_id}/history-diagnostics",
        "/providers/{provider_id}/launch-options",
        "/providers/{provider_id}/mcp",
        "/providers/{provider_id}/plugins",
        "/providers/{provider_id}/status",
        "/providers/{provider_id}/usage-context-diagnostics",
        "/sessions",
        "/sessions/dashboard/stats",
        "/sessions/projects",
        "/sessions/{project_folder}/{session_id}",
        "/statusline",
        "/statusline/check-nodejs",
        "/statusline/powerline-presets",
        "/statusline/presets",
        "/usage/blocks",
        "/usage/daily",
        "/usage/export",
        "/usage/monthly",
        "/usage/sessions",
        "/usage/summary",
        "/users/github/{login}",
        "/users/history",
    ),
    "admin_or_team_director": tuple(_DIRECTOR_READ_TARGETS),
    "agent_or_user": (
        *_SHIM_READ_TARGETS,
        "/agent-mail/authentication-status",
        "/agent-mail/messages",
        "/external/agent-mail/actors/me",
        "/external/agent-mail/members",
        "/external/agent-mail/requests/{message_id}/status",
        "/external/agent-mail/requests/{message_id}/wait",
        "/external/agent-mail/supervisor-inbox",
        "/external/agent-mail/threads/{message_id}",
    ),
    "ticket": (
        "/agent-bridge/sessions/{target}/attachments",
        "/supervisor-sessions/{session_id}/terminal-ticket",
    ),
}

API_DOCUMENTATION_PATHS = frozenset({"/docs", "/docs/oauth2-redirect", "/openapi.json", "/redoc"})
READ_AUTHORITY: dict[tuple[str, str], ReadAuthority] = {
    ("GET", settings.api_v1_prefix + path): authority
    for authority, paths in _V1_READS.items()
    for path in paths
}
READ_AUTHORITY.update({
    (method, path): "user"
    for method in ("GET", "HEAD")
    for path in API_DOCUMENTATION_PATHS
})
READ_AUTHORITY[("GET", "/health")] = "public"
READ_AUTHORITY[("GET", "/")] = "public"

_READ_METHODS = frozenset({"GET", "HEAD"})
_OPERATOR_HEADER = "x-synth-city-operator-token"
_MAIL_HEADER = "x-synth-city-session-token"
_EXTERNAL_ACTOR_READS = frozenset(
    settings.api_v1_prefix + path
    for path in _V1_READS["agent_or_user"]
    if path.startswith("/external/agent-mail/")
)

_MOUNTED_SHIM_TARGETS = {
    settings.api_v1_prefix + path: targets for path, targets in _SHIM_READ_TARGETS.items()
}
_AGENT_BRIDGE_TICKET_PATH = settings.api_v1_prefix + "/agent-bridge/token"
_TEAM_SUMMARY_PATH = settings.api_v1_prefix + "/agent-teams/presets/{preset_id}/summary"

# Use the existing session lifecycle without declaring an eager app-wide
# Depends(get_db). The dependency is an async generator.
_read_db = asynccontextmanager(cast(Callable[[Request], AsyncIterator[AsyncSession]], get_db))


def read_identity(request: Request) -> ReadIdentity | None:
    """Return the identity already authenticated by the app read gate."""
    return getattr(request.state, "read_authority_identity", None)


def read_team_scope(request: Request | None) -> frozenset[int] | None:
    """Team filter for an agent read. Human reads have no agent filter."""
    if request is None:
        return None
    return getattr(request.state, "read_authority_team_ids", None)


def is_supervisor_read(request: Request | None) -> bool:
    """True only for a read the gate admitted from SUPERVISOR_READS for a managed Supervisor."""
    return request is not None and getattr(request.state, "supervisor_read", False) is True


def is_admin_read_session(request: Request | None) -> bool:
    if request is None or request.method not in _READ_METHODS:
        return False
    identity = read_identity(request)
    return isinstance(identity, Principal) and identity.role == "admin"


async def require_user_or_legacy_operator(
    request: Request,
    x_synth_city_operator_token: str | None = Header(default=None),
) -> Principal | ActorReadIdentity | Literal["emergency_key"] | None:
    """Use the app-authenticated user for switched reads, a Supervisor read the gate admitted, or the old key check."""
    if not signin_enabled():
        await require_operator(x_synth_city_operator_token)
        return None
    identity = read_identity(request)
    if isinstance(identity, Principal) or identity == "emergency_key":
        return identity
    if isinstance(identity, ActorReadIdentity) and is_supervisor_read(request):
        return identity
    raise HTTPException(401, detail="signin_required")


async def require_agent_or_user(
    request: Request,
    x_synth_city_session_token: str | None = Header(default=None),
    x_synth_city_operator_token: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> ReadIdentity | None:
    """The person, agent or operator key that the read gate checked, or the old check with sign-in off. (#3250)

    A Supervisor passes only with a read that the gate admitted from SUPERVISOR_READS.
    """
    if not signin_enabled():
        return await require_mail_session_or_operator(
            x_synth_city_session_token, x_synth_city_operator_token, db, request,
        )
    identity = read_identity(request)
    if identity is None or (isinstance(identity, ActorReadIdentity) and not is_supervisor_read(request)):
        raise HTTPException(401, detail="signin_required")
    return identity


async def _authenticate_read(
    request: Request, *, allow_mail: bool,
) -> ReadIdentity:
    operator_token = request.headers.get(_OPERATOR_HEADER)
    mail_token = request.headers.get(_MAIL_HEADER)
    has_user_session = USER_SESSION_HEADER in request.headers
    if allow_mail and mail_token and not has_user_session and operator_token is None:
        async with _read_db(request) as db:
            identity = await mail_session(mail_token, db)
            if identity is not None:
                return identity
        raise HTTPException(401, detail="session_token_required")
    if not has_user_session and operator_token is None:
        raise HTTPException(401, detail="signin_required")
    if not has_user_session and not mail_token:
        await require_operator(operator_token)
        return "emergency_key"

    async with _read_db(request) as db:
        context = await operator_write_context(request.headers.get("origin"), mail_token, db)
        return await resolve_principal(request, db, context, source="read_authority")


async def _scope_shim_read(request: Request, path: str, identity: ReadIdentity | None) -> ReadIdentity:
    from app.api.v1.external_agent_mail import external_actor
    from app.services.supervisor_ownership import teams_acting

    is_mail = isinstance(identity, MailAgentSession)
    identity_team = identity.team_preset_id if is_mail else None
    team_ids = frozenset({identity_team}) if identity_team is not None else frozenset()
    async with _read_db(request) as db:
        authorization = request.headers.get("authorization")
        if authorization is not None or SESSION_HEADER in request.headers:
            actor = await external_actor(request, authorization, db)
            actor_id = actor.id
            caller = getattr(request.state, "supervisor_caller", None)
            if caller is not None:
                actor_teams = caller.teams
            else:
                owned_teams = await teams_acting(db, actor_id)
                actor_teams = frozenset(owned_teams if owned_teams is not None else await db.scalars(
                    select(AgentTeamPreset.id).where(AgentTeamPreset.supervisor_actor_id == actor_id)
                ))
            if is_mail:
                team_ids &= actor_teams
            else:
                team_ids = actor_teams
                identity = ActorReadIdentity(actor_id, actor_teams)
        if not team_ids:
            raise HTTPException(403, detail="not_team_member")

        targets = _MOUNTED_SHIM_TARGETS[path]
        params = dict(request.query_params)
        params.update(request.path_params)
        if targets:
            team = await team_for_route(db, targets, params)
            if team not in team_ids:
                raise HTTPException(403, detail="not_team_member")
            if path == _TEAM_SUMMARY_PATH:
                for parameter, kind in (("scope_id", "scope"), ("work_item_id", "work_item")):
                    if parameter in params and await team_for_route(db, ((kind, parameter),), params) != team:
                        raise HTTPException(403, detail="not_team_member")
        request.state.read_authority_team_ids = team_ids
    return identity


async def _supervisor_read(request: Request, targets: tuple[tuple[TargetKind, str], ...] | Literal["filter"]) -> None:
    """Admit a listed read for a managed Supervisor, only on a team it acts for now."""
    async with _read_db(request) as db:
        # The header is present here, so this resolves the pane or refuses (S3b); it never returns None.
        caller = await resolve_supervisor_caller(request, db)
        params = dict(request.query_params)
        params.update(request.path_params)
        if targets != "filter":
            if await team_for_route(db, targets, params) not in caller.teams:
                raise HTTPException(403, detail="supervisor_team_not_acting")
        else:
            # Each resource filter must name one of its teams before the list resolves it, so another team's
            # campaign, scope or slot is never read and a missing one answers the same as a forbidden one.
            # A repeated parameter checks its last value, which is also the one the list uses.
            for parameter, kind in _SUPERVISOR_LIST_FILTERS:
                if parameter in request.query_params and (
                    await team_for_route(db, ((kind, parameter),), params) not in caller.teams
                ):
                    raise HTTPException(403, detail="supervisor_team_not_acting")
    request.state.read_authority_team_ids = caller.teams
    request.state.read_authority_identity = ActorReadIdentity(caller.actor_id, caller.teams)
    request.state.supervisor_read = True


async def authorize_attachment_ticket(request: Request) -> ReadIdentity:
    """Use the mounted read identity or authenticate a standalone request."""
    identity = read_identity(request)
    return identity if identity is not None else await _authenticate_read(request, allow_mail=False)


async def _enforce_read_authority(request: Request, path: str) -> None:
    key = (request.method, path)
    if key in ROUTE_AUTHORITY:
        return
    authority = READ_AUTHORITY.get(key)
    if authority is None:
        raise HTTPException(500, detail="Read authority is not configured")
    if SESSION_HEADER in request.headers and key in SUPERVISOR_READS:
        # The Supervisor's own grant replaces the user check; its teams never exceed its owner's.
        await _supervisor_read(request, SUPERVISOR_READS[key])
        return
    if authority in {"public", "ticket"}:
        # Ticket handlers verify their exact target and ticket purpose inline.
        return
    via_supervisor = SESSION_HEADER in request.headers
    if path in _EXTERNAL_ACTOR_READS and (
        via_supervisor or (
            request.headers.get("authorization")
            and USER_SESSION_HEADER not in request.headers
            and _OPERATOR_HEADER not in request.headers
        )
    ):
        # These routes already authenticate an actor and restrict its reads.
        # The existing actor dependency, not the header itself, grants access.
        return

    allow_agent = authority == "agent_or_user" and (
        path != _AGENT_BRIDGE_TICKET_PATH or request.query_params.get("purpose") == "attachment"
    )
    shim_read = allow_agent and path in _MOUNTED_SHIM_TARGETS
    actor_only = (
        shim_read
        and (via_supervisor or (
            "authorization" in request.headers
            and not any(header in request.headers for header in (_MAIL_HEADER, _OPERATOR_HEADER, USER_SESSION_HEADER))
        ))
    )
    identity = None if actor_only else await _authenticate_read(request, allow_mail=allow_agent)
    if shim_read and (actor_only or isinstance(identity, MailAgentSession)):
        identity = await _scope_shim_read(request, path, identity)
    if authority == "admin" and identity != "emergency_key":
        if not isinstance(identity, Principal) or identity.role != "admin":
            raise HTTPException(403, detail={"code": "admin_required"})
    if authority == "admin_or_team_director" and isinstance(identity, Principal) and identity.role != "admin":
        targets = _DIRECTOR_READ_TARGETS[path.removeprefix(settings.api_v1_prefix)]
        async with _read_db(request) as db:
            team_id = await team_for_route(db, targets, request.path_params)
            if team_id is None or not await is_active_team_director(db, team_id, identity.user_id):
                raise HTTPException(403, detail={"code": "not_team_director"})
    request.state.read_authority_identity = identity


async def require_read_authority(connection: HTTPConnection) -> None:
    """Apply the sign-in read gate once to the effective app route."""
    if not isinstance(connection, Request) or not signin_enabled():
        return
    if SESSION_HEADER not in connection.headers:
        await validate_supplied_operator_key(connection.headers.get(_OPERATOR_HEADER))
    if connection.method in _READ_METHODS:
        route = connection.scope.get("fastapi", {}).get("effective_route_context") or connection.scope["route"]
        await _enforce_read_authority(connection, route.path_format)


def protect_api_documentation(route: Route) -> Route:
    """Keep FastAPI's built-in docs responses behind the same read gate."""
    async def protected(request: Request) -> Response:
        await supervisor_header_gate(request)
        if signin_enabled():
            await validate_supplied_operator_key(request.headers.get(_OPERATOR_HEADER))
            await _enforce_read_authority(request, route.path_format)
        return await route.endpoint(request)

    return Route(route.path, protected, methods=route.methods, name=route.name, include_in_schema=False)
