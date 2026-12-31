"""Owner lifecycle, status and confined terminal for managed Supervisor sessions."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from functools import partial
from hashlib import sha256
from typing import Literal
from uuid import uuid4

from anyio import CancelScope, move_on_after
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app import database
from app.api.v1.agent_bridge.router import _is_same_origin
from app.api.v1.deps import route_principal
from app.api.v1.read_authority import ReadIdentity, _authenticate_read, read_identity
from app.config import settings
from app.database import get_db
from app.models.database import SupervisorSession, SupervisorWriterReservation
from app.models.schemas import (
    BridgeAttachmentDeleteResponse, BridgeAttachmentListResponse, BridgeAttachmentPasteResponse, BridgeAttachmentResponse,
)
from app.services import access_revocation, factory_audit_service as audit
from app.services.agent_bridge.attachments import AttachmentNotFound, agent_bridge_attachment_service as attachments
from app.services.agent_bridge.terminal_access import refusal_protocol, user_ticket_principal
from app.services.bridge_terminal_tokens import (
    LOCAL_REQUEST_REQUIRED, TERMINAL_PROTOCOL_PREFIX, SupervisorTerminalPurpose, TerminalTokenStore, TicketPrincipal,
    refused_as_not_local, token_from_protocol_header,
)
from app.services.cc_bridge.pty_relay import parse_control_message
from app.services.principal import Principal
from app.services.supervisor_ownership import teams_acting
from app.services.supervisor_sessions import pane_hub, service, writer
from app.services.supervisor_sessions.charter import CHAT_REVISION
from app.services.supervisor_sessions.pane_input import InputBatch, InputItem
from app.services.supervisor_sessions.team_supervisors import TeamSupervisors, read_team_supervisors
from app.services.supervisor_sessions.terminal_authority import supervisor_terminal_role, visible_roles
from app.services.team_directors_service import serialize_policy_write


def _launch_refusal(exc: service.SupervisorSessionError) -> JSONResponse:
    """`detail` stays the code older clients know; `failure_code` names the failed launch step (#2564)."""
    if exc.failure_code is None:
        raise HTTPException(exc.status, detail=exc.code) from exc
    return JSONResponse({"detail": exc.code, "failure_code": exc.failure_code}, status_code=exc.status)


router = APIRouter()
logger = logging.getLogger(__name__)
_terminal_tickets = TerminalTokenStore(digest_keys=True)
# How long an old client can hold the size of the pane, and how often to look whether it left (#3563).
OLD_VIEWER_SECONDS = 60
RESIZE_RETRY_SECONDS = 5
_terminal_purposes: dict[str, SupervisorTerminalPurpose] = {"watch": "supervisor_watch", "type": "supervisor_type"}
_terminal_connections: dict[str, "_TerminalConnection"] = {}
_TERMINAL_CLOSE_SECONDS = 5


class SupervisorSessionView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    actor_id: int
    owner_user_id: int
    preset_id: int
    scope_id: int
    provider: str
    model: str | None
    effort: str | None
    permission_mode: service.PermissionMode
    state: str
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    end_reason: str | None
    # The admin who stopped another person's Supervisor. The user directory has the name.
    stopped_by_admin_id: int | None
    # It was started with the current chat rules. Without them, chat needs a fresh start.
    chat_ready: bool = Field(validation_alias=AliasChoices("chat_ready", "chat_revision"))

    @field_validator("chat_ready", mode="before")
    @classmethod
    def _has_the_current_chat_rules(cls, value: bool | int | None) -> bool:
        return value is True or value == CHAT_REVISION

    @field_validator("permission_mode", mode="before")
    @classmethod
    def _an_old_session_asks(cls, value: str | None) -> str:
        return value or service.OLD_SESSION_MODE


class SupervisorSessionRead(SupervisorSessionView):
    # What the caller may do in the Supervisor's terminal: its owner types, watchers only watch.
    my_role: Literal["type", "watch"]
    # Hints for the owner: a restart, or a resume, looks possible. The restart checks everything again.
    can_restart: bool = False
    can_resume: bool = False
    # The teams that a running Supervisor acts for now. Empty: it runs, but it serves no team.
    serves: list[int] | None = None


class SupervisorInputWait(BaseModel):
    reason: str
    since: datetime


class SupervisorSessionDetail(SupervisorSessionRead):
    waiting_input: SupervisorInputWait | None = None

    @classmethod
    def from_session(cls, session: SupervisorSession, access: dict | None = None) -> "SupervisorSessionDetail":
        detail = cls.model_validate(
            {**SupervisorSessionView.model_validate(session).model_dump(), **(access or {"my_role": "watch"})})
        if session.state == "running" and session.waiting_input_reason and session.waiting_input_since:
            detail.waiting_input = SupervisorInputWait(reason=session.waiting_input_reason, since=session.waiting_input_since)
        return detail


class SupervisorAttachmentPaste(BaseModel):
    model_config = ConfigDict(extra="forbid")

    submit: bool = False
    prefix: str = Field(default="", max_length=4000)
    suffix: str = Field(default="", max_length=4000)
    connection_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


@router.post("", response_model=SupervisorSessionView, status_code=201)
async def launch(payload: service.SupervisorLaunch, request: Request, db: AsyncSession = Depends(get_db)):
    principal = route_principal(request)
    # Release the session touch before taking the policy write lock.
    await db.commit()
    try:
        return await service.launch(db, principal, payload)
    except service.SupervisorSessionError as exc:
        return _launch_refusal(exc)


async def _visible_sessions(request: Request, db: AsyncSession, query) -> list[tuple[SupervisorSession, dict]]:
    """Own sessions, sessions the caller may watch, and every session for admins, each with what the caller may do."""
    try:
        principal = service.require_user(read_identity(request))
    except service.SupervisorSessionError as exc:
        raise HTTPException(exc.status, detail=exc.code) from exc
    sessions = list((await db.scalars(query)).all())
    roles = await visible_roles(db, principal.user_id, principal.role, sessions)
    hints = await service.restart_hints(db, principal.user_id, sessions)
    serves = {session.id: await teams_acting(db, session.actor_id)
              for session in sessions if session.id in roles and session.state == "running"}
    return [(session, {"my_role": roles[session.id], "can_restart": can_restart, "can_resume": can_resume,
                       "serves": sorted(teams) if (teams := serves.get(session.id)) is not None else None})
            for session in sessions if session.id in roles
            for can_restart, can_resume in [hints.get(session.id, (False, False))]]


@router.get("", response_model=list[SupervisorSessionRead])
async def list_sessions(request: Request, db: AsyncSession = Depends(get_db)):
    visible = await _visible_sessions(request, db, select(SupervisorSession).order_by(SupervisorSession.id.desc()))
    return [
        SupervisorSessionRead.model_validate({**SupervisorSessionView.model_validate(session).model_dump(), **access})
        for session, access in visible
    ]


@router.get("/launch-options", response_model=service.SupervisorLaunchOptions)
async def get_launch_options(
    request: Request, provider: Literal["claude-code", "codex-cli"],
    preset_id: int = Query(gt=0, le=2**31 - 1), db: AsyncSession = Depends(get_db),
):
    try:
        principal = service.require_user(read_identity(request))
        return await service.launch_options(db, principal, preset_id, provider)
    except service.SupervisorSessionError as exc:
        raise HTTPException(exc.status, detail=exc.code) from exc


@router.get("/teams", response_model=TeamSupervisors)
async def list_team_supervisors(request: Request, db: AsyncSession = Depends(get_db)):
    try:
        principal = service.require_user(read_identity(request))
    except service.SupervisorSessionError as exc:
        raise HTTPException(exc.status, detail=exc.code) from exc
    return await read_team_supervisors(db, principal.user_id)


@router.get("/{session_id}", response_model=SupervisorSessionDetail)
async def get_session(session_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    visible = await _visible_sessions(request, db, select(SupervisorSession).where(SupervisorSession.id == session_id))
    if not visible:
        raise HTTPException(404, detail="supervisor_session_missing")
    [(session, access)] = visible
    return SupervisorSessionDetail.from_session(session, access)


@router.post("/{session_id}/stop", response_model=SupervisorSessionView)
async def stop(session_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    principal = route_principal(request)
    await db.commit()
    try:
        return await service.stop(db, principal, session_id)
    except service.SupervisorSessionError as exc:
        raise HTTPException(exc.status, detail=exc.code) from exc


@router.post("/{session_id}/restart", response_model=SupervisorSessionView)
async def restart(
    session_id: int, payload: service.SupervisorRestart, request: Request, db: AsyncSession = Depends(get_db),
):
    principal = route_principal(request)
    await db.commit()
    try:
        return await service.restart(db, principal, session_id, payload)
    except service.SupervisorSessionError as exc:
        return _launch_refusal(exc)


async def _attachment_session(
    db: AsyncSession, session_id: int, identity: ReadIdentity | None,
) -> tuple[SupervisorSession, TicketPrincipal]:
    if identity != "emergency_key" and (
        not isinstance(identity, Principal) or identity.credential not in {"session", "emergency_key"}
    ):
        raise HTTPException(403, detail="supervisor_session_not_owner")
    session = await db.get(SupervisorSession, session_id)
    if session is None:
        raise HTTPException(403, detail="supervisor_session_not_owner")
    principal = await user_ticket_principal(db, identity)
    # Attachment access depends on ownership even if terminal typing roles expand.
    if not principal.emergency_key and (
        principal.user_id != session.owner_user_id or await supervisor_terminal_role(db, principal, session) != "type"
    ):
        raise HTTPException(403, detail="supervisor_session_not_owner")
    return session, principal


def _attachment_target(session_id: int) -> str:
    return f"supervisor-session:{session_id}"


@router.post("/{session_id}/attachments", response_model=BridgeAttachmentResponse)
async def upload_attachment(
    session_id: int, request: Request, file: UploadFile = File(...),
    template: str | None = Form(default=None), prompt: str | None = Form(default=None),
    db: AsyncSession = Depends(get_db),
):
    identity = route_principal(request)
    content = await file.read(settings.bridge_attachment_max_bytes + 1)
    # Serialize the quota decision and creation with other policy writes.
    await db.commit()
    await serialize_policy_write(db)
    _, principal = await _attachment_session(db, session_id, identity)
    try:
        return await attachments.create_attachment(
            db, target=_attachment_target(session_id), supervisor_session_id=session_id,
            content=content, original_filename=file.filename, template=template, prompt=prompt,
            created_by="emergency_key" if principal.emergency_key else f"user:{principal.user_id}",
        )
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


@router.get("/{session_id}/attachments", response_model=BridgeAttachmentListResponse)
async def list_attachments(session_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    await _attachment_session(db, session_id, read_identity(request))
    return BridgeAttachmentListResponse(attachments=await attachments.list_attachments(
        db, target=_attachment_target(session_id), supervisor_session_id=session_id,
    ))


@router.delete("/{session_id}/attachments/{attachment_id}", response_model=BridgeAttachmentDeleteResponse)
async def delete_attachment(session_id: int, attachment_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    identity = route_principal(request)
    await db.commit()
    await serialize_policy_write(db)
    await _attachment_session(db, session_id, identity)
    try:
        return await attachments.delete_attachment(
            db, target=_attachment_target(session_id), attachment_id=attachment_id, supervisor_session_id=session_id,
        )
    except AttachmentNotFound as exc:
        raise HTTPException(404, detail="supervisor_attachment_missing") from exc


def _connection_ref(token: str) -> str:
    # Keep the reference distinct from both the ticket and its storage digest.
    return sha256(f"supervisor-connection:{token}".encode()).hexdigest()


@router.get("/{session_id}/terminal-ticket")
async def terminal_ticket(
    session_id: int, request: Request, response: Response, purpose: Literal["watch", "type"] = "watch",
    db: AsyncSession = Depends(get_db),
):
    session = await db.get(SupervisorSession, session_id)
    identity = await _authenticate_read(request, allow_mail=False)
    if session is None or session.state != "running" or not session.pane_id or (
        not isinstance(identity, Principal) and identity != "emergency_key"
    ):
        raise HTTPException(403, detail="supervisor_terminal_not_allowed")
    principal = await user_ticket_principal(db, identity)
    role = await supervisor_terminal_role(db, principal, session)
    if role is None or (purpose == "type" and role != "type"):
        raise HTTPException(403, detail="supervisor_terminal_not_allowed")
    response.headers["Cache-Control"] = "no-store"
    token = _terminal_tickets.issue(
        session.pane_id, _terminal_purposes[purpose], principal=principal, supervisor_session_id=session.id,
    )
    if purpose == "type":
        return {"token": token, "connection_id": _connection_ref(token)}
    return {"token": token}


async def _close_terminal(websocket: WebSocket, code: int, reason: str) -> None:
    try:
        with move_on_after(_TERMINAL_CLOSE_SECONDS):
            await websocket.send_json({"type": "closed", "code": code, "reason": reason})
            await websocket.close(code=code, reason=reason)
    except (WebSocketDisconnect, OSError, RuntimeError):
        pass  # The peer may have already disconnected.


class _TerminalConnection:
    def __init__(
        self, socket: WebSocket, session: SupervisorSession, principal: TicketPrincipal, purpose: writer.TerminalMode,
        connection_id: str, *, knows_sizes: bool = False,
    ) -> None:
        self.socket = socket
        self.session = session
        self.principal = principal
        self.purpose = purpose
        self.id = connection_id
        self.actor = audit.derive_actor(actor_kind="operator")
        self.ended: asyncio.Future[tuple[int, str]] = asyncio.get_running_loop().create_future()
        self.peer_closed = False
        self.reservation: SupervisorWriterReservation | None = None
        self.other_terminal_busy = False
        self.batch = InputBatch()
        self.heartbeat_at: float | None = None
        self.knows_sizes = knows_sizes
        # The size that the person who types wants, since when, and when to ask for it (#3563).
        self.wanted_size: tuple[int, int] | None = None
        self.wanted_since = 0.0
        self.resize_at: float | None = None
        self.access = access_revocation.LiveConnection(
            self.id, principal, session.pane_id, session.pane_pid, session.pane_proc_start,
            purpose == "type", self.revoke, supervisor_session_id=session.id,
        )

    def end(self, code: int, reason: str) -> None:
        if not self.ended.done():
            if code == 1000 and not self.peer_closed:
                # Only a client's normal detach can end normally. A controller
                # or hub ending without that request needs a visible reason.
                code, reason = 1011, "terminal_ended"
            self.ended.set_result((code, reason))

    def peer_disconnected(self, code: int | None) -> None:
        self.peer_closed = True
        # A browser can close normally without a status (reported as 1005),
        # or send 1001 when leaving the page. These are peer-requested ends.
        if code in (1000, 1001, 1005):
            self.end(1000, "detach")
        else:
            self.end(1001, "disconnect")

    async def revoke(self, reason: str) -> None:
        self.end(access_revocation.AUTHORITY_ENDED, reason)

    def offer(self, frame: dict) -> None:
        if not self.ended.done() and not self.subscriber.offer(frame):
            self.end(1001, "output_backlog")

    def clear_writer(self) -> None:
        self.reservation = None
        self.heartbeat_at = None
        self.wanted_size = self.resize_at = None
        self.batch = InputBatch()

    def writer_lost(self) -> None:
        if self.reservation is not None:
            self.clear_writer()
            logger.info("Supervisor terminal typing displaced session=%s reason=writer_lost", self.session.id)
            self.offer(writer.WRITER_LOST)

    async def release(self, reason: writer.ReleaseReason) -> None:
        self.clear_writer()
        async with database.AsyncSessionLocal() as db:
            # By connection identity: a disconnect can interrupt the acquisition after its commit.
            await writer.release_ref(db, self.session.id, holder_ref=self.id, reason=reason, now=datetime.utcnow(),
                                     actor=self.actor)

    async def check_access(self) -> bool:
        if self.ended.done():
            return False
        if not await access_revocation.connection_allowed(self.access):
            await self.revoke("access_ended")
        return not self.ended.done()

    def still_holds(self, reservation: SupervisorWriterReservation) -> bool:
        """Without a wait, for the last check before tmux gets a command."""
        return self.reservation is reservation and not self.ended.done()

    async def hold(self, *, typing: bool = False) -> SupervisorWriterReservation | None:
        reservation = self.reservation
        if reservation is None or not await self.check_access():
            return None
        async with database.AsyncSessionLocal() as db:
            live = await writer.hold(db, reservation.id, holder_ref=self.id, now=datetime.utcnow(), typing=typing)
        if not live:
            self.writer_lost()
        if live and self.still_holds(reservation):
            return reservation
        return None

    async def report_writer_status(self) -> None:
        if (self.purpose != "type" or self.principal.emergency_key or self.reservation is not None
                or not await self.check_access()):
            return
        async with database.AsyncSessionLocal() as db:
            busy = await writer.other_terminal_is_typing(db, session_id=self.session.id, holder_ref=self.id,
                                                         now=datetime.utcnow())
        if busy != self.other_terminal_busy:
            self.other_terminal_busy = busy
            self.offer({"type": "writer_status", "busy": busy})

    async def set_mode(self, read_only: bool) -> None:
        if read_only:
            if self.reservation is not None:
                await self.release("detach")
        elif self.purpose == "type" and self.reservation is None:
            async def attempt() -> writer.Acquired | None:
                if not await self.check_access():
                    return None
                async with database.AsyncSessionLocal() as db:
                    return await writer.acquire(
                        db, session_id=self.session.id, holder_kind="emergency" if self.principal.emergency_key else "terminal",
                        holder_ref=self.id, user_id=self.principal.user_id, now=datetime.utcnow(), actor=self.actor,
                    )

            try:
                # Input that arrives during the wait stays in the socket and is applied afterwards.
                acquired = await writer.wait_for_chat(attempt)
            except writer.WriterBusy as error:
                self.offer({"type": "writer_busy", "holder": error.holder})
                return
            if acquired is None:
                return
            self.reservation = acquired.reservation
            self.other_terminal_busy = False
            self.heartbeat_at = asyncio.get_running_loop().time() + writer.WRITER_HEARTBEAT_SECONDS
            _notify_displaced(acquired.displaced)
            if acquired.displaced:
                self.hub.takeovers += 1  # a paste without a connection and a chat message see it here
            # A second acquisition can displace this writer while the first commit returns.
            if not await self.hold():
                return
        self.offer({"type": "mode", "readOnly": self.reservation is None})

    async def write(self, items: list[InputItem]) -> None:
        reservation = self.reservation
        if not items or reservation is None or not await self.check_access():
            return
        try:
            await self.hub.write(reservation, items, still_typing=partial(self.still_holds, reservation))
        except writer.WriterLost:
            self.writer_lost()
        except pane_hub.PaneBusy:
            self.offer({"type": "pane_busy"})

    def want_size(self, *size: object) -> None:
        """An old client never changes the size."""
        if (not self.knows_sizes or self.reservation is None
                or not all(type(side) is int and side > 0 for side in size)):
            return
        now = asyncio.get_running_loop().time()
        if self.wanted_size is None:
            self.wanted_since = now
        self.wanted_size, self.resize_at = size, now

    async def resize(self) -> None:
        """An old client that is connected holds the size, but not for longer than its time."""
        clock = asyncio.get_running_loop().time
        reservation = await self.hold()
        if reservation is None or self.wanted_size is None:
            return
        limit = self.wanted_since + OLD_VIEWER_SECONDS
        try:
            done = await self.hub.resize(reservation, *self.wanted_size, end_old_viewers=clock() >= limit,
                                         authorize=self.check_access,
                                         still_typing=partial(self.still_holds, reservation))
        except writer.WriterLost:
            self.writer_lost()
            return
        if self.reservation is not reservation:
            return  # displaced meanwhile: nothing is wanted any more
        if done:
            self.wanted_size = self.resize_at = None
        else:
            self.resize_at = min(limit, clock() + RESIZE_RETRY_SECONDS)

    async def receive(self) -> None:
        clock = asyncio.get_running_loop().time
        incoming = asyncio.create_task(self.socket.receive())
        try:
            while not self.ended.done():
                deadlines = [due for due in (self.heartbeat_at, self.batch.next_flush_at, self.resize_at)
                             if due is not None]
                timeout = max(0, min(deadlines) - clock()) if deadlines else None
                done, _ = await asyncio.wait((incoming,), timeout=timeout)
                if done:
                    message = incoming.result()
                    if message["type"] == "websocket.disconnect":
                        self.peer_disconnected(message.get("code"))
                        return
                    incoming = asyncio.create_task(self.socket.receive())
                    text = message.get("text") or ""
                    control = parse_control_message(text) if text else None
                    if control is not None:
                        if control["type"] == "pong":
                            self.subscriber.pong()
                        elif control["type"] == "mode" and isinstance(control.get("readOnly"), bool):
                            await self.set_mode(control["readOnly"])
                        elif control["type"] == "resize":
                            self.want_size(control.get("cols"), control.get("rows"))
                    elif await self.hold(typing=True):
                        data = message.get("bytes") or text.encode()
                        items, notice = self.batch.feed(data, now=clock())
                        if notice is not None:
                            self.offer(notice)
                        await self.write(items)
                if self.heartbeat_at is not None and clock() >= self.heartbeat_at and await self.hold():
                    self.heartbeat_at = clock() + writer.WRITER_HEARTBEAT_SECONDS
                await self.write(self.batch.flush(now=clock()))
                if self.resize_at is not None and clock() >= self.resize_at:
                    await self.resize()
        finally:
            incoming.cancel()
            await asyncio.gather(incoming, return_exceptions=True)

    async def send(self) -> None:
        while not self.ended.done():
            frame = await self.subscriber.receive()
            if self.ended.done():
                return
            if isinstance(frame, bytes):
                await self.socket.send_bytes(frame)
            elif frame["type"] == "closed":
                self.end(frame["code"], frame["reason"])
            else:
                await self.socket.send_json(frame)
                if frame["type"] == "ping":
                    await self.report_writer_status()

    async def run(self) -> None:
        clock = asyncio.get_running_loop().time
        started = clock()
        access_revocation.register(self.access)
        _terminal_connections[self.id] = self
        subscribed = attached = False
        try:
            async with database.AsyncSessionLocal() as db:
                await writer.audit_attach(db, self.session, self.actor, user_id=self.principal.user_id,
                                          mode=self.purpose, break_glass=self.principal.emergency_key)
                await db.commit()
            attached = True
            logger.info("Supervisor terminal attach session=%s mode=%s reason=attached", self.session.id, self.purpose)
            self.hub = pane_hub.get_pane_hub(self.session)
            self.subscriber = await self.hub.subscribe(self.id, knows_sizes=self.knows_sizes)
            subscribed = True
            if await self.check_access():
                await self.report_writer_status()
                tasks = (asyncio.create_task(self.receive()), asyncio.create_task(self.send()))
                try:
                    done, _ = await asyncio.wait((*tasks, self.ended), return_when=asyncio.FIRST_COMPLETED)
                    for task in done.intersection(tasks):
                        task.result()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except pane_hub.PaneGone:
            self.end(pane_hub.PANE_GONE_CODE, pane_hub.PANE_GONE_REASON)
        except WebSocketDisconnect as error:
            self.peer_disconnected(error.code)
        except (OSError, RuntimeError, SQLAlchemyError):
            self.end(1011, "terminal_error")
        finally:
            self.end(1011, "terminal_ended")
            code, reason = self.ended.result()
            logger.info("Supervisor terminal end session=%s code=%s reason=%s", self.session.id, code, reason)
            access_revocation.unregister(self.id)
            _terminal_connections.pop(self.id, None)
            with CancelScope(shield=True):
                try:
                    try:
                        if self.purpose == "type":
                            await self.release("revoked" if code == access_revocation.AUTHORITY_ENDED else "disconnect")
                    finally:
                        try:
                            if subscribed:
                                await self.hub.unsubscribe(self.id)
                        finally:
                            if attached:
                                async with database.AsyncSessionLocal() as db:
                                    await writer.audit_detach(db, self.session, self.actor, user_id=self.principal.user_id,
                                                              duration_seconds=clock() - started, reason=reason)
                                    await db.commit()
                finally:
                    if not self.peer_closed:
                        await _close_terminal(self.socket, code, reason)


def _notify_displaced(holders: tuple[str, ...]) -> None:
    for holder in holders:
        connection = _terminal_connections.get(holder)
        if connection is not None:
            connection.writer_lost()


@asynccontextmanager
async def _paste_reservation(
    session_id: int, principal: TicketPrincipal, connection_id: str | None,
) -> AsyncIterator[tuple[SupervisorWriterReservation, _TerminalConnection | None]]:
    if connection_id is not None:
        connection = _terminal_connections.get(connection_id)
        if (connection is None or connection.session.id != session_id or connection.principal != principal
                or connection.purpose != "type"):
            raise writer.WriterLost()
        reservation = await connection.hold()
        if reservation is None:
            raise writer.WriterLost()
        yield reservation, connection
        return

    actor = audit.derive_actor(actor_kind="operator")
    holder_ref = uuid4().hex
    async with database.AsyncSessionLocal() as db:
        async def attempt() -> writer.Acquired:
            with CancelScope(shield=True):
                return await writer.acquire(
                    db, session_id=session_id, holder_kind="paste", holder_ref=holder_ref, user_id=principal.user_id,
                    now=datetime.utcnow(), actor=actor,
                )

        acquired = await writer.wait_for_chat(attempt)
        try:
            _notify_displaced(acquired.displaced)
            yield acquired.reservation, None
        finally:
            with CancelScope(shield=True):
                await writer.release(
                    db, acquired.reservation.id, holder_ref=holder_ref, reason="done", now=datetime.utcnow(), actor=actor,
                )


@router.post("/{session_id}/attachments/{attachment_id}/paste", response_model=BridgeAttachmentPasteResponse)
async def paste_attachment(
    session_id: int, attachment_id: int, payload: SupervisorAttachmentPaste, request: Request,
    db: AsyncSession = Depends(get_db),
):
    session, principal = await _attachment_session(db, session_id, route_principal(request))
    target = _attachment_target(session_id)
    try:
        prompt = await attachments.attachment_prompt(
            db, target=target, attachment_id=attachment_id, supervisor_session_id=session_id,
            prefix=payload.prefix, suffix=payload.suffix,
        )
    except AttachmentNotFound as exc:
        raise HTTPException(404, detail="supervisor_attachment_missing") from exc
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    # The writer uses its own transaction. Release any session touch before acquiring it.
    await db.commit()
    try:
        async with _paste_reservation(session_id, principal, payload.connection_id) as (reservation, connection):
            async def authorize() -> bool:
                if connection is not None:
                    return await connection.check_access() and connection.reservation is reservation
                async with database.AsyncSessionLocal() as auth_db:
                    return await access_revocation.still_allowed(
                        auth_db, principal, supervisor_session_id=session_id, target=session.pane_id,
                        pane_pid=session.pane_pid, pane_proc_start=session.pane_proc_start, interactive=True,
                        require_recorded_start=True,
                    )

            hub = pane_hub.get_pane_hub(session)
            await hub.paste_text(reservation, prompt, submit=payload.submit, authorize=authorize,
                                 still_typing=partial(connection.still_holds, reservation) if connection else None)
    except (writer.WriterBusy, writer.WriterLost) as exc:
        raise HTTPException(409, detail=writer.WriterBusy.code) from exc
    except pane_hub.PaneBusy as exc:
        raise HTTPException(409, detail="pane_busy") from exc
    except OSError as exc:
        raise HTTPException(409, detail=pane_hub.PANE_GONE_REASON) from exc
    return BridgeAttachmentPasteResponse(pasted=True, submitted=payload.submit, target=target)


@router.websocket("/{session_id}/terminal")
async def terminal(websocket: WebSocket, session_id: int, purpose: str = "watch", sizes: str = ""):
    """``sizes=1`` says that the client follows the size of the pane. Clients before v4.8 do not say it (#3563)."""
    token = token_from_protocol_header(websocket.headers.get("sec-websocket-protocol", ""))
    origin = websocket.headers.get("origin", "")
    if origin and not _is_same_origin(origin, websocket):
        await websocket.accept(subprotocol=refusal_protocol(token))
        await _close_terminal(websocket, 4403, "invalid_origin")
        return
    async with database.AsyncSessionLocal() as db:
        session = await db.get(SupervisorSession, session_id)
        grant = _terminal_tickets.consume_grant(
            token, session.pane_id, _terminal_purposes[purpose], supervisor_session_id=session_id,
        ) if token and session is not None and session.pane_id and purpose in _terminal_purposes else None
        principal = grant.principal if grant is not None else None
        not_local = refused_as_not_local(principal, websocket)
        if not not_local and isinstance(principal, TicketPrincipal) and await access_revocation.still_allowed(
            db, principal, supervisor_session_id=session_id, target=session.pane_id, pane_pid=session.pane_pid,
            pane_proc_start=session.pane_proc_start, interactive=purpose == "type", require_recorded_start=True,
        ):
            connection = _TerminalConnection(
                websocket, session, principal, "type" if purpose == "type" else "watch", _connection_ref(token),
                knows_sizes=sizes == "1",
            )
        else:
            connection = None
    if connection is None:
        if not_local:
            # A browser reads the reason only when the handshake returns its protocol.
            await websocket.accept(subprotocol=f"{TERMINAL_PROTOCOL_PREFIX}{token}")
            await _close_terminal(websocket, 4403, LOCAL_REQUEST_REQUIRED)
            return
        await websocket.accept(subprotocol=refusal_protocol(token))
        await _close_terminal(websocket, access_revocation.AUTHORITY_ENDED, "access_ended")
        return
    await websocket.accept(subprotocol=f"{TERMINAL_PROTOCOL_PREFIX}{token}")
    await connection.run()
