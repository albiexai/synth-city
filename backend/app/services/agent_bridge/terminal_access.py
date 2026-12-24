"""#2191: who may open a bridge terminal when sign-in is on, and which pane it opens.

Admins and the emergency key may watch any discovered agent session. A signed-in member may watch a pane
with a live slot binding to a team they direct. Preview, ticket issuance, and attach enforce that rule.
Nothing here writes to the database.
"""

import asyncio
import subprocess
from dataclasses import dataclass

from fastapi import HTTPException, Request, WebSocket
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import AgentPaneBinding, AgentTeamSlot, TeamDirector
from app.services.agent_bridge import discovery
from app.services.bridge_terminal_tokens import LOCAL_REQUEST_REQUIRED, TERMINAL_PROTOCOL_PREFIX, TicketPrincipal
from app.services.principal import Principal
from app.services.supervisor_sessions.tmux import SUPERVISOR_SESSION_PREFIX
from app.services.user_bootstrap import bootstrap_user_id
from app.services.user_sessions import required_signin, signin_enabled
from app.utils import peer_process


_SUPERVISOR_FENCE = "supervisor_pane_fenced"


def _resolve_legacy_session(target: str) -> str | None:
    try:
        result = subprocess.run(
            ["tmux", "display-message", "-p", "-t", target, "#{session_name}"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    name = result.stdout.removesuffix("\n")
    return name if result.returncode == 0 and name and "\n" not in name else None


async def refuse_supervisor_pane(target: str) -> None:
    if signin_enabled():
        name = await asyncio.to_thread(_resolve_legacy_session, target)
        if name is None or name.startswith(SUPERVISOR_SESSION_PREFIX):
            raise HTTPException(403, detail={"code": _SUPERVISOR_FENCE, "message": "Use the Supervisor terminal"})


async def allow_legacy_terminal(websocket: WebSocket, target: str) -> bool:
    try:
        await refuse_supervisor_pane(target)
    except HTTPException:
        await websocket.close(code=4403, reason=_SUPERVISOR_FENCE)
        return False
    return True


def refusal_protocol(token: str) -> str | None:
    """The protocol a refused handshake returns under required sign-in: a browser drops a handshake without it and
    reads no close code. None with the switch off, where a refusal is answered as before."""
    return f"{TERMINAL_PROTOCOL_PREFIX}{token}" if token and required_signin() else None


async def close_refused(websocket: WebSocket, token: str, code: int, reason: str) -> None:
    """Refuse before any terminal access. Under required sign-in, complete the handshake first, so that the client can
    read why. With the switch off, refuse the handshake itself: the client gets HTTP 403, as before."""
    if required_signin():
        await websocket.accept(subprotocol=refusal_protocol(token))
    await websocket.close(code=code, reason=reason)


async def close_not_local(websocket: WebSocket, token: str) -> None:
    """Refuse the ticket of a local session so that the client can read why. A close before the handshake would reach
    it as a plain HTTP 403, and a browser drops a handshake that does not return its protocol."""
    await websocket.accept(subprotocol=f"{TERMINAL_PROTOCOL_PREFIX}{token}")
    await websocket.close(code=4403, reason=LOCAL_REQUEST_REQUIRED)


@dataclass(frozen=True)
class DiscoveredPane:
    pane_id: str
    pid: int


def _discovered_pid(value: object) -> int | None:
    """The pane pid from a discovery record: ASCII decimal digits only, positive."""
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        return None
    try:
        pid = int(value)
    except ValueError:  # longer than Python's integer string limit
        return None
    return pid if pid > 0 else None


def discovered_pane(target: str) -> DiscoveredPane | None:
    """The pane id and pid of the one discovered session at exactly this target, from the same discovery record."""
    matches = [session for session in discovery.discover_agent_sessions() if session.get("tmux_target") == target]
    if len(matches) != 1:
        return None
    pane_id, pid = matches[0].get("pane_id"), _discovered_pid(matches[0].get("pid"))
    if not isinstance(pane_id, str) or not pane_id or pid is None:
        return None
    return DiscoveredPane(pane_id, pid)


async def pane_start(pane: DiscoveredPane) -> str | None:
    panes = [entry for entry in await asyncio.to_thread(peer_process.list_tmux_panes) if entry.pane_id == pane.pane_id]
    if len(panes) != 1 or panes[0].dead or panes[0].pid != pane.pid:
        return None
    return peer_process.live_tmux_pane_start(panes[0])


async def pane_slot_binding(db: AsyncSession, pane: DiscoveredPane, expected_start: str | None = None) -> int | None:
    """The team slot this live pane is bound to, or None when any step is missing, stale or ambiguous."""
    start = await pane_start(pane)
    if start is None or (expected_start is not None and expected_start != start):
        return None
    slots = await _bound_slots(db, pane.pid, start)
    return slots[0] if len(slots) == 1 else None


async def _bound_slots(db: AsyncSession, pid: int, start: str) -> list[int]:
    """Slots bound to this pane process. The inner join drops a binding whose slot is NULL or deleted; the preset
    check drops one that points at another team's slot. A unique constraint allows one binding per pane process, so
    more than one row is not expected, and the caller refuses it."""
    return list((await db.execute(
        select(AgentPaneBinding.slot_id)
        .join(AgentTeamSlot, AgentTeamSlot.id == AgentPaneBinding.slot_id)
        .where(
            AgentPaneBinding.pane_pid == pid,
            AgentPaneBinding.pane_proc_start == start,
            AgentPaneBinding.preset_id == AgentTeamSlot.preset_id,
        )
        .limit(2)
    )).scalars().all())


async def _directs_bound_pane(
    db: AsyncSession, pane: DiscoveredPane, user_id: int, expected_start: str | None = None,
) -> bool:
    slot_id = await pane_slot_binding(db, pane, expected_start)
    director_id = await db.scalar(
        select(TeamDirector.user_id)
        .join(AgentTeamSlot, AgentTeamSlot.preset_id == TeamDirector.preset_id)
        .where(AgentTeamSlot.id == slot_id, TeamDirector.user_id == user_id)
    )
    return director_id is not None


async def user_ticket_principal(db: AsyncSession, identity: Principal | str) -> TicketPrincipal:
    if identity == "emergency_key":
        return TicketPrincipal(await bootstrap_user_id(db), None, True)
    if isinstance(identity, Principal):
        return TicketPrincipal(identity.user_id, identity.session_id, identity.credential == "emergency_key",
                               local_only=identity.sign_in_method == "local")
    raise HTTPException(403, detail={"code": "admin_required"})


async def authorize_terminal_ticket(request: Request, db: AsyncSession, target: str) -> TicketPrincipal:
    """Authorize a sign-in-on ticket and retain the user's authenticated identity."""
    # The read gate skips this inline-authority route, so authenticate the caller with the gate's own rules.
    from app.api.v1.read_authority import _authenticate_read

    identity = await _authenticate_read(request, allow_mail=False)
    await refuse_supervisor_pane(target)
    pane = discovered_pane(target)
    if pane is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    if identity == "emergency_key":
        return await user_ticket_principal(db, identity)
    if isinstance(identity, Principal) and (
        identity.role == "admin" or await _directs_bound_pane(db, pane, identity.user_id)
    ):
        return await user_ticket_principal(db, identity)
    raise HTTPException(status_code=403, detail={"code": "admin_required"})


async def require_preview_pane_id(target: str, request: Request) -> str:
    """Return the pane ID that this request may capture."""
    from app import database
    from app.api.v1.read_authority import read_identity

    if signin_enabled():
        identity = read_identity(request)
        if identity != "emergency_key" and (
            not isinstance(identity, Principal) or identity.role not in {"admin", "member"}
        ):
            raise HTTPException(status_code=401, detail="signin_required")
        await refuse_supervisor_pane(target)
        if isinstance(identity, Principal) and identity.role == "member":
            pane = await asyncio.to_thread(discovered_pane, target)
            if pane is None:
                raise HTTPException(status_code=404, detail="session_not_found")
            async with database.AsyncSessionLocal() as db:
                allowed = await _directs_bound_pane(db, pane, identity.user_id)
            if not allowed:
                raise HTTPException(status_code=403, detail={"code": "admin_required"})
            return pane.pane_id

    pane_id = await asyncio.to_thread(discovery.discovered_pane_id, target)
    if pane_id is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    return pane_id
