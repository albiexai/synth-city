"""#2191: who may open a bridge terminal when sign-in is on, and which pane it opens.

Admins and the emergency key may watch any discovered agent session. A signed-in member or team Director may watch
only a discovered session whose pane is bound to a current team slot. Every check fails closed: a missing, ambiguous
or inconsistent fact refuses. Nothing here writes to the database.
"""

import asyncio
from dataclasses import dataclass

from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import AgentPaneBinding, AgentTeamSlot, TeamDirector
from app.services.agent_bridge import discovery
from app.services.principal import Principal
from app.services.user_sessions import signin_enabled
from app.utils import peer_process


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


async def pane_slot_binding(db: AsyncSession, pane: DiscoveredPane) -> int | None:
    """The team slot this live pane is bound to, or None when any step is missing, stale or ambiguous."""
    panes = [entry for entry in await asyncio.to_thread(peer_process.list_tmux_panes) if entry.pane_id == pane.pane_id]
    if len(panes) != 1 or panes[0].dead or panes[0].pid != pane.pid:
        return None
    start = peer_process.live_tmux_pane_start(panes[0])
    if start is None:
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


async def attach_binding_ok(pane: DiscoveredPane) -> bool:
    """Re-check a member's binding at attach on its own short-lived session, closed before the relay starts.

    The attach route must not hold a request session: it would stay open, with its transaction, for the whole
    terminal session (V2 finding 978)."""
    from app import database

    async with database.AsyncSessionLocal() as db:
        return await pane_slot_binding(db, pane) is not None


async def authorize_terminal_ticket(request: Request, db: AsyncSession, target: str) -> bool:
    """Refuse a sign-in-on terminal ticket the caller may not have. Return whether attach must re-check the binding."""
    # The read gate skips this inline-authority route, so authenticate the caller with the gate's own rules.
    from app.api.v1.read_authority import _authenticate_read

    identity = await _authenticate_read(request, allow_mail=False)
    pane = discovered_pane(target)
    if pane is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    if identity == "emergency_key" or (isinstance(identity, Principal) and identity.role == "admin"):
        return False
    if await pane_slot_binding(db, pane) is None:
        raise HTTPException(status_code=403, detail={"code": "admin_required"})
    return True


async def require_preview_pane_id(target: str, request: Request) -> str:
    """Return the pane ID that this request may capture."""
    from app import database
    from app.api.v1.read_authority import read_identity

    if signin_enabled():
        identity = read_identity(request)
        if isinstance(identity, Principal) and identity.role == "member":
            pane = await asyncio.to_thread(discovered_pane, target)
            if pane is None:
                raise HTTPException(status_code=404, detail="session_not_found")
            async with database.AsyncSessionLocal() as db:
                slot_id = await pane_slot_binding(db, pane)
                director_id = await db.scalar(
                    select(TeamDirector.user_id)
                    .join(AgentTeamSlot, AgentTeamSlot.preset_id == TeamDirector.preset_id)
                    .where(AgentTeamSlot.id == slot_id, TeamDirector.user_id == identity.user_id)
                )
            if director_id is None:
                raise HTTPException(status_code=403, detail={"code": "admin_required"})
            return pane.pane_id
        if identity != "emergency_key" and not (isinstance(identity, Principal) and identity.role == "admin"):
            raise HTTPException(status_code=401, detail="signin_required")

    pane_id = await asyncio.to_thread(discovery.discovered_pane_id, target)
    if pane_id is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    return pane_id
