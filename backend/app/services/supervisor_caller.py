"""Authenticate a managed Supervisor by the local process behind its request."""

import re
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path

from fastapi import HTTPException, Request, WebSocketException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import HTTPConnection

from app.config import settings
from app.models.database import FactoryUser, MailExternalActor, SupervisorSession
from app.services.maintainer_caller import maintainer_header_gate
from app.services.user_sessions import USER_SESSION_HEADER

SESSION_HEADER = "X-Synth-City-Supervisor-Session"
SUPERVISOR_WRITES: frozenset[tuple[str, str]] = frozenset(
    (method, settings.api_v1_prefix + "/agent-teams" + path)
    for method, path in (
        ("POST", "/presets/{preset_id}/work-items/{item_id}/end-stopped"),
        ("PUT", "/github-scopes/{scope_id}/work-items/{work_item_id}/disposition"),
        ("DELETE", "/github-scopes/{scope_id}/work-items/{work_item_id}/disposition"),
        ("POST", "/github-work-items/{work_item_id}/retry"),
        ("PUT", "/presets/{preset_id}/dispatch-pause"),
        ("POST", "/campaigns/{campaign_id}/snapshot/recompute"),
        ("POST", "/presets/{preset_id}/work-items/{item_id}/recovery-merge"),
    )
)

_MAIL_ROUTES = frozenset(
    (method, settings.api_v1_prefix + "/external/agent-mail" + path)
    for method, path in (
        ("POST", "/supervisor-checkin"),
        ("POST", "/messages"),
        ("POST", "/campaign-summaries/{request_id}"),
        ("POST", "/context-requests"),
        ("POST", "/handoffs"),
        ("POST", "/threads/{message_id}/replies"),
        ("PUT", "/work-items/{work_item_id}/difficulty"),
        ("POST", "/requests/{message_id}/ack"),
        ("POST", "/requests/{message_id}/actor-ack"),
        ("POST", "/maintainer-messages"),
        ("POST", "/maintainer-messages/{message_id}/read"),
    )
)
_CONVERSATION_ROUTES = frozenset(
    ("POST", settings.api_v1_prefix + "/conversation" + path)
    for path in ("/replies", "/confirmations/{reference}/claim")
)
_SETUP_PROPOSAL_ROUTES = frozenset({("POST", settings.api_v1_prefix + "/factory/setup-proposals")})
OTHER_CREDENTIALS = ("authorization", "x-synth-city-operator-token", USER_SESSION_HEADER,
                      "x-synth-city-session-token", "x-synth-city-proposed-session-token")


@dataclass(frozen=True)
class SupervisorCaller:
    session_id: int
    actor_id: int
    owner_user_id: int
    teams: frozenset[int]


def supervisor_route_key(request: Request) -> tuple[str, str]:
    route = request.scope.get("fastapi", {}).get("effective_route_context") or request.scope.get("route")
    return request.method, getattr(route, "path_format", "")


async def supervisor_header_gate(connection: HTTPConnection) -> None:
    """Restrict the maintainer's token and the pane credential before any route-specific authority runs."""
    from app.api.v1.read_authority import (
        _AGENT_BRIDGE_TICKET_PATH, _EXTERNAL_ACTOR_READS, _MOUNTED_SHIM_TARGETS, SUPERVISOR_READS,
    )

    maintainer_header_gate(connection)
    if SESSION_HEADER not in connection.headers:
        return
    if not isinstance(connection, Request):
        raise WebSocketException(1008, reason="supervisor_route_not_allowed")
    method, path = key = supervisor_route_key(connection)
    if key in SUPERVISOR_WRITES or key in SUPERVISOR_READS or key in _MAIL_ROUTES or key in _CONVERSATION_ROUTES or key in _SETUP_PROPOSAL_ROUTES:
        return
    if method in {"GET", "HEAD"} and (
        path in _EXTERNAL_ACTOR_READS or path in _MOUNTED_SHIM_TARGETS and path != _AGENT_BRIDGE_TICKET_PATH
    ):
        return
    raise HTTPException(403, detail="supervisor_route_not_allowed")


def _is_direct(request: Request) -> bool:
    if any(name in {"origin", "referer", "cookie", "forwarded", "via"}
           or name.startswith(("sec-fetch-", "x-forwarded-")) for name in request.headers):
        return False
    hosts = request.headers.getlist("host")
    server = request.scope.get("server")
    if len(hosts) != 1 or server is None:
        return False
    match = re.fullmatch(r"(\[[0-9a-fA-F.]*:[0-9a-fA-F:.]+\]|[0-9.]+):([0-9]{1,5})", hosts[0])
    if not match or int(match[2]) != server[1]:
        return False
    try:
        return ip_address(match[1].strip("[]")).is_loopback
    except ValueError:
        return False


def _boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


async def resolve_supervisor_caller(
    request: Request, db: AsyncSession, *, fresh: bool = False,
) -> SupervisorCaller | None:
    """Resolve the current pane, owner, actor and team scope for this request."""
    from app.api.v1.agent_teams import _is_loopback_request
    from app.api.v1.deps import resolve_request_pane_detailed
    from app.services.supervisor_ownership import teams_acting

    ids = request.headers.getlist(SESSION_HEADER)
    if not ids:
        return None
    cached = getattr(request.state, "supervisor_caller", None)
    if cached is not None and not fresh:
        return cached
    if not _is_loopback_request(request):
        raise HTTPException(403, detail="loopback_required")
    if not _is_direct(request):
        raise HTTPException(403, detail="supervisor_request_not_direct")
    if any(header in request.headers for header in OTHER_CREDENTIALS):
        raise HTTPException(400, detail="supervisor_mixed_credentials")

    pane = resolve_request_pane_detailed(request, max_parent_walk=16, supervisor_server=True).pane
    if pane is None:
        raise HTTPException(403, detail="pane_unresolved")
    boot_id = _boot_id()
    if not boot_id or len(ids) != 1 or not re.fullmatch(r"[1-9][0-9]{0,18}", ids[0]):
        raise HTTPException(403, detail="supervisor_pane_not_bound")
    session_id = int(ids[0])
    if session_id >= 2**63:
        raise HTTPException(403, detail="supervisor_pane_not_bound")
    session = SupervisorSession
    binding = (await db.execute(
        select(session.actor_id, session.owner_user_id)
        .join(FactoryUser, FactoryUser.id == session.owner_user_id)
        .join(MailExternalActor, MailExternalActor.id == session.actor_id)
        .where(
            session.id == session_id, session.state == "running", session.ended_at.is_(None),
            session.pane_pid == pane.pane_pid, session.pane_proc_start == pane.pane_proc_start,
            session.boot_id == boot_id, FactoryUser.removed_at.is_(None),
            MailExternalActor.revoked_at.is_(None), MailExternalActor.owner_user_id == session.owner_user_id,
        )
    )).one_or_none()
    if binding is None:
        raise HTTPException(403, detail="supervisor_pane_not_bound")
    teams = await teams_acting(db, binding.actor_id)
    if teams is None:
        raise HTTPException(403, detail="supervisor_pane_not_bound")

    caller = SupervisorCaller(session_id, binding.actor_id, binding.owner_user_id, frozenset(teams))
    request.state.supervisor_caller = caller
    return caller
