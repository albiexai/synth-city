"""Recheck terminal authority and retire connections after changes commit."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import database
from app.models.database import (
    AgentTeamPreset, FactoryUser, MailAgentSession, MailExternalActor, SupervisorSession, UserSession,
)
from app.services.host_sign_of_life import progress as loop_progress
from app.services.agent_bridge import terminal_access
from app.services.bridge_terminal_tokens import (
    ActorTicketPrincipal, MailTicketPrincipal, TerminalGrant, TerminalPrincipal, TicketPrincipal,
)
from app.services.team_targets import team_for
from app.services.user_sessions import SESSION_END_COLUMNS, _utc_now, session_has_ended

logger = logging.getLogger(__name__)
AUTHORITY_ENDED = 4401
_TOUCH_INTERVAL = timedelta(minutes=1)
_PENDING = "terminal_authority_rechecks"


async def _user_session(db: AsyncSession, principal: TicketPrincipal):
    now = _utc_now()
    row = (await db.execute(
        select(FactoryUser.role, *SESSION_END_COLUMNS).join(UserSession, UserSession.user_id == FactoryUser.id).where(
            UserSession.id == principal.session_id, UserSession.user_id == principal.user_id,
            FactoryUser.removed_at.is_(None),
        )
    )).one_or_none()
    if row is None:
        return None
    if session_has_ended(row, now):
        return None
    return row


async def _supervisor_allowed(
    db: AsyncSession, principal: TerminalPrincipal, session_id: int, *, target: str, pane_pid: int | None,
    pane_proc_start: str | None, interactive: bool, require_recorded_start: bool,
) -> bool:
    from app.services.supervisor_sessions.terminal_authority import supervisor_terminal_role

    session = await db.get(SupervisorSession, session_id, populate_existing=True)
    if (session is None or session.state != "running" or not session.pane_id or session.pane_id != target
            or session.pane_pid is None or session.pane_pid != pane_pid or not session.pane_proc_start):
        return False
    if (require_recorded_start or pane_proc_start is not None) and pane_proc_start != session.pane_proc_start:
        return False
    role = await supervisor_terminal_role(db, principal, session)
    return role == "type" or (role == "watch" and not interactive)


async def still_allowed(
    db: AsyncSession, principal: TerminalPrincipal, *, target: str, pane_pid: int | None,
    pane_proc_start: str | None, interactive: bool, require_recorded_start: bool = False,
    supervisor_session_id: int | None = None,
) -> bool:
    if supervisor_session_id is not None:
        # A Supervisor pane follows the session row and its roles, never the bridge rules below.
        return await _supervisor_allowed(
            db, principal, supervisor_session_id, target=target, pane_pid=pane_pid,
            pane_proc_start=pane_proc_start, interactive=interactive, require_recorded_start=require_recorded_start,
        )
    if isinstance(principal, TicketPrincipal):
        if principal.emergency_key:
            return True
        row = await _user_session(db, principal)
        if row is None:
            return False
        if row.role == "admin":
            return True
        # A live Director watch must retain the process identity captured at startup.
        if interactive or (require_recorded_start and not pane_proc_start):
            return False
        pane = await asyncio.to_thread(terminal_access.discovered_pane, target)
        return pane is not None and pane.pid == pane_pid and await terminal_access._directs_bound_pane(
            db, pane, principal.user_id, pane_proc_start,
        )
    if isinstance(principal, MailTicketPrincipal):
        session = await db.get(MailAgentSession, principal.session_id, populate_existing=True)
        if (session is None or session.closed_at is not None or session.mailbox_status == "offline"
                or session.source != "mcp" or session.member_id != principal.member_id
                or session.tmux_target != target or not principal.pane_id
                or session.pane_id != principal.pane_id or principal.pane_pid is None
                or session.pid != principal.pane_pid or session.bound_pane_pid != principal.pane_pid
                or not principal.pane_proc_start or session.bound_pane_proc_start != principal.pane_proc_start):
            return False
        pane = await asyncio.to_thread(terminal_access.discovered_pane, target)
        return (pane is not None and pane.pane_id == principal.pane_id and pane.pid == principal.pane_pid
                and await terminal_access.pane_start(pane) == principal.pane_proc_start)
    if isinstance(principal, ActorTicketPrincipal):
        if await team_for(db, "pane", target) != principal.team_id:
            return False
        return await db.scalar(
            select(MailExternalActor.id).join(AgentTeamPreset, AgentTeamPreset.supervisor_actor_id == MailExternalActor.id)
            .where(AgentTeamPreset.id == principal.team_id, MailExternalActor.id == principal.actor_id,
                   MailExternalActor.revoked_at.is_(None))
        ) is not None
    return False


@dataclass(frozen=True)
class LiveConnection:
    connection_id: str
    principal: TerminalPrincipal
    target: str
    pane_pid: int | None
    pane_proc_start: str | None
    interactive: bool
    close: Callable[[str], Awaitable[None]]
    supervisor_session_id: int | None = None


_connections: dict[str, LiveConnection] = {}
_deadlines: dict[str, asyncio.TimerHandle] = {}
_tasks: set[asyncio.Task] = set()


def _schedule(coro: Coroutine[Any, Any, Any]) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_task_finished)


def _task_finished(task: asyncio.Task) -> None:
    _tasks.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.warning("Terminal authority recheck failed (%s)", type(task.exception()).__name__)


async def drain() -> None:
    """Wait for the enqueued rechecks and deadline setup tasks in tests."""
    while _tasks:
        await asyncio.gather(*tuple(_tasks))


def register(conn: LiveConnection) -> None:
    _connections[conn.connection_id] = conn
    if isinstance(conn.principal, TicketPrincipal) and conn.principal.session_id is not None:
        _schedule(_set_deadline(conn, conn.principal))


def unregister(connection_id: str) -> None:
    _connections.pop(connection_id, None)
    deadline = _deadlines.pop(connection_id, None)
    if deadline is not None:
        deadline.cancel()


async def _close(conn: LiveConnection) -> bool:
    if _connections.get(conn.connection_id) is not conn:
        return False
    unregister(conn.connection_id)
    await conn.close("access_ended")
    return True


async def _set_deadline(conn: LiveConnection, principal: TicketPrincipal) -> None:
    async with database.AsyncSessionLocal() as db:
        row = await _user_session(db, principal)
        expires_at = row.expires_at if row is not None else None
    if expires_at is None:
        await _close(conn)
    elif _connections.get(conn.connection_id) is conn:
        loop = asyncio.get_running_loop()
        delay = max(0, (expires_at - _utc_now()).total_seconds())
        _deadlines[conn.connection_id] = loop.call_at(loop.time() + delay, lambda: _schedule(_close(conn)))


async def connection_allowed(conn: LiveConnection) -> bool:
    async with database.AsyncSessionLocal() as db:
        return await still_allowed(db, conn.principal, target=conn.target, pane_pid=conn.pane_pid,
                                   pane_proc_start=conn.pane_proc_start, interactive=conn.interactive,
                                   require_recorded_start=True, supervisor_session_id=conn.supervisor_session_id)


async def terminal_grant_allowed(grant: TerminalGrant, pane_pid: int | None) -> bool:
    principal = grant.principal
    if principal is None:
        return False
    if grant.supervisor_session_id is not None:
        async with database.AsyncSessionLocal() as db:
            return await still_allowed(db, principal, target=grant.target, pane_pid=pane_pid, pane_proc_start=None,
                                       interactive=grant.purpose == "interactive",
                                       supervisor_session_id=grant.supervisor_session_id)
    if not isinstance(principal, TicketPrincipal):
        return False
    if principal.emergency_key:
        return True
    async with database.AsyncSessionLocal() as db:
        return await still_allowed(db, principal, target=grant.target, pane_pid=pane_pid, pane_proc_start=None,
                                   interactive=grant.purpose == "interactive")


async def recheck(user_id: int | None = None) -> int:
    closed = 0
    for conn in tuple(_connections.values()):
        if user_id is not None and getattr(conn.principal, "user_id", None) != user_id:
            continue
        if not await connection_allowed(conn):
            closed += await _close(conn)
    return closed


async def touch_connection(principal: TicketPrincipal) -> None:
    async with database.AsyncSessionLocal.begin() as db:
        row = await _user_session(db, principal)
        if row is not None:
            now = _utc_now()
            await db.execute(update(UserSession).where(
                UserSession.id == principal.session_id, UserSession.revoked_at.is_(None),
                UserSession.expires_at > now, UserSession.last_used_at <= now - _TOUCH_INTERVAL,
            ).values(last_used_at=now))


def _after_commit(session) -> None:
    transaction = session.get_nested_transaction() or session.get_transaction()
    pending = session.info[_PENDING]
    users = pending.pop(transaction, set())
    if transaction is not None and transaction.parent is not None:
        pending.setdefault(transaction.parent, set()).update(users)
    elif None in users:
        _schedule(recheck())
    else:
        for user_id in users:
            _schedule(recheck(user_id))


def _after_transaction_end(session, transaction) -> None:
    session.info[_PENDING].pop(transaction, None)


def recheck_after_commit(db: AsyncSession, *, user_id: int | None = None) -> None:
    session = db.sync_session
    if _PENDING not in session.info:
        session.info[_PENDING] = {}
        event.listen(session, "after_commit", _after_commit)
        event.listen(session, "after_transaction_end", _after_transaction_end)
    # A nested commit promotes its requests. Its rollback discards only its own requests.
    transaction = session.get_nested_transaction() or session.get_transaction() or session.begin()
    session.info[_PENDING].setdefault(transaction, set()).add(user_id)


@asynccontextmanager
async def revocation_sweep():
    async def sweep():
        while True:
            await asyncio.sleep(10)
            try:
                await recheck()
            except Exception as exc:
                logger.warning("Terminal authority sweep failed (%s)", type(exc).__name__)
            loop_progress.completed("revocation")

    task = asyncio.create_task(sweep())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
