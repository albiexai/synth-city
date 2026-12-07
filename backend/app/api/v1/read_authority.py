"""Authority for reads when user sign-in is configured."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Literal, cast

from fastapi import Header, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import HTTPConnection
from starlette.routing import Route

from app.api.v1.deps import mail_session, operator_write_context, require_operator
from app.api.v1.route_authority import ROUTE_AUTHORITY
from app.config import settings
from app.database import get_db
from app.models.database import MailAgentSession
from app.services.principal import Principal, resolve_principal
from app.services.user_sessions import USER_SESSION_HEADER, signin_enabled

ReadAuthority = Literal["public", "user", "admin", "agent_or_user", "ticket"]
ReadIdentity = Principal | MailAgentSession | Literal["emergency_key"]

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
        "/agent-teams/github-work-items/{item_id}/scope-revisions",
        "/agent-teams/presets/{preset_id}",
        "/agent-teams/presets/{preset_id}/activity",
        "/agent-teams/presets/{preset_id}/directors",
        "/agent-teams/presets/{preset_id}/github-scopes",
        "/agent-teams/presets/{preset_id}/github-work-items",
        "/agent-teams/presets/{preset_id}/terminal-revisions",
        "/cc-bridge/sessions",
        "/cc-bridge/sessions/{target}/preview",
        "/factory/audit-events",
        "/factory/campaigns",
        "/factory/campaigns/{campaign_id}/bottlenecks",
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
        "/agent-teams/github-scopes/{scope_id}/workspaces/readiness",
        "/agent-teams/presets/{preset_id}/supervisor",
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
        "/factory/context-keys",
        "/harness-scope",
        "/health/memory-diagnostics",
        "/hooks",
        "/hooks/{event}",
        "/installation/checks",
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
    ),
    "agent_or_user": (
        "/agent-mail/agent/inbox",
        "/agent-mail/authentication-status",
        "/agent-mail/messages",
        "/agent-mail/messages/{message_id}/thread",
        "/agent-mail/team",
        "/agent-teams/campaign-design-reviews",
        "/agent-teams/github-pull-summaries/{scope_id}/{pull_number}",
        "/agent-teams/github-scopes/{scope_id}/coordination-request",
        "/agent-teams/github-work-items/{item_id}/approval-requests",
        "/agent-teams/github-work-items/{item_id}/leader-recovery/release-workspace/context",
        "/agent-teams/github-work-items/{item_id}/remaining-work-context",
        "/agent-teams/github-work-items/{item_id}/review-binding",
        "/agent-teams/presets",
        "/agent-teams/presets/{preset_id}/human-actions",
        "/agent-teams/presets/{preset_id}/summary",
        "/external/agent-mail/actors/me",
        "/external/agent-mail/members",
        "/external/agent-mail/requests/{message_id}/status",
        "/external/agent-mail/requests/{message_id}/wait",
        "/external/agent-mail/supervisor-inbox",
        "/external/agent-mail/threads/{message_id}",
    ),
    "ticket": (
        "/agent-bridge/sessions/{target}/attachments",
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
_WORK_ITEM_REVISIONS = settings.api_v1_prefix + "/agent-teams/github-work-items/{item_id}/scope-revisions"
_EXTERNAL_ACTOR_READS = frozenset(
    settings.api_v1_prefix + path
    for path in _V1_READS["agent_or_user"]
    if path.startswith("/external/agent-mail/")
)

# Use the existing session lifecycle without declaring an eager app-wide
# Depends(get_db). The dependency is an async generator.
_read_db = asynccontextmanager(cast(Callable[[Request], AsyncIterator[AsyncSession]], get_db))


def read_identity(request: Request) -> ReadIdentity | None:
    """Return the identity already authenticated by the app read gate."""
    return getattr(request.state, "read_authority_identity", None)


def is_admin_read_session(request: Request | None) -> bool:
    if request is None or request.method not in _READ_METHODS:
        return False
    identity = read_identity(request)
    return isinstance(identity, Principal) and identity.role == "admin"


async def require_user_or_legacy_operator(
    request: Request,
    x_synth_city_operator_token: str | None = Header(default=None),
) -> Principal | Literal["emergency_key"] | None:
    """Use the app-authenticated user for switched reads, or the old key check."""
    if not signin_enabled():
        await require_operator(x_synth_city_operator_token)
        return None
    identity = read_identity(request)
    if isinstance(identity, Principal) or identity == "emergency_key":
        return identity
    raise HTTPException(401, detail="signin_required")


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


async def _enforce_read_authority(request: Request, path: str) -> None:
    key = (request.method, path)
    if key in ROUTE_AUTHORITY:
        return
    authority = READ_AUTHORITY.get(key)
    if authority is None:
        raise HTTPException(500, detail="Read authority is not configured")
    if authority in {"public", "ticket"}:
        # Ticket handlers verify their exact target and ticket purpose inline.
        return
    if (
        path in _EXTERNAL_ACTOR_READS
        and request.headers.get("authorization")
        and USER_SESSION_HEADER not in request.headers
        and _OPERATOR_HEADER not in request.headers
    ):
        # These routes already authenticate an actor and restrict its reads.
        # The existing actor dependency, not the header itself, grants access.
        return

    identity = await _authenticate_read(
        request, allow_mail=authority == "agent_or_user" or path == _WORK_ITEM_REVISIONS,
    )
    if authority == "admin" and identity != "emergency_key":
        if not isinstance(identity, Principal) or identity.role != "admin":
            raise HTTPException(403, detail={"code": "admin_required"})
    request.state.read_authority_identity = identity


async def require_read_authority(connection: HTTPConnection) -> None:
    """Apply the sign-in read gate once to the effective app route."""
    if not isinstance(connection, Request) or connection.method not in _READ_METHODS or not signin_enabled():
        return
    route = connection.scope.get("fastapi", {}).get("effective_route_context") or connection.scope["route"]
    await _enforce_read_authority(connection, route.path_format)


def protect_api_documentation(route: Route) -> Route:
    """Keep FastAPI's built-in docs responses behind the same read gate."""
    async def protected(request: Request) -> Response:
        if signin_enabled():
            await _enforce_read_authority(request, route.path_format)
        return await route.endpoint(request)

    return Route(route.path, protected, methods=route.methods, name=route.name, include_in_schema=False)
