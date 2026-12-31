"""One writer at a time per Supervisor pane, and the audit of terminal access. Never records console contents."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
import time
from typing import Any, Literal, TypeVar

from sqlalchemy import ColumnElement, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import SupervisorSession, SupervisorWriterReservation as Reservation
from app.services import factory_audit_service as audit

WRITER_HEARTBEAT_SECONDS = 15
WRITER_TIMEOUT_SECONDS = 60
TYPING_SAVE_SECONDS = 5
WRITER_LOST = {"type": "writer_lost"}
# One chat message holds the pane for a few seconds. The owner's input waits for it instead of being refused.
CHAT_WAIT_SECONDS = 12
CHAT_RETRY_SECONDS = 0.25

HolderKind = Literal["terminal", "paste", "emergency", "chat"]
ReleaseReason = Literal["detach", "disconnect", "revoked", "timeout", "done", "session_ended", "break_glass"]
TerminalMode = Literal["type", "watch"]
_HOLDER_TEXT = {"terminal": "the owner's terminal", "paste": "a paste", "emergency": "break-glass", "chat": "a chat message"}
_Result = TypeVar("_Result")
_clock, _pause = time.monotonic, asyncio.sleep


class WriterBusy(Exception):
    status = 409
    code = "supervisor_writer_busy"

    def __init__(self, kind: str | None):
        # Who holds the pane, in words. Never an id, a reference or a user.
        self.holder = _HOLDER_TEXT.get(kind, "another writer")
        # None: the holder had already gone when the refused caller asked who it was.
        self.kind = kind
        super().__init__(self.holder)


class WriterLost(Exception):
    """The caller no longer holds the reservation. Its input was dropped."""


@dataclass(frozen=True)
class Acquired:
    reservation: Reservation
    # Holders whose reservation ended here. The caller tells each one WRITER_LOST.
    displaced: tuple[str, ...]


def _expired_before(now: datetime) -> datetime:
    return now - timedelta(seconds=WRITER_TIMEOUT_SECONDS)


async def _session(db: AsyncSession, session_id: int) -> SupervisorSession | None:
    return await db.get(SupervisorSession, session_id)


async def _audit_writer(
    db: AsyncSession, event: str, session: SupervisorSession | None, actor: dict[str, Any], *, holder_kind: str,
    reason: str | None = None, user_id: int | None = None,
) -> None:
    await audit.record_event(
        db, event_kind=f"supervisor_writer.{event}", source="supervisor_sessions", occurred_at=datetime.utcnow(),
        actor=actor, team_preset_id=session.preset_id if session else None,
        scope_id=session.scope_id if session else None, sanitized_reason=reason,
        after_values={"supervisor_session_id": session.id if session else None, "holder_kind": holder_kind,
                      "user_id": user_id},
    )


async def _end_live(
    db: AsyncSession, session_id: int, now: datetime, reason: ReleaseReason, *, expired_only: bool,
) -> list[tuple[str, str, int | None]]:
    """End the live reservation in one conditional UPDATE and return (holder_kind, holder_ref, user_id)."""
    condition = [Reservation.supervisor_session_id == session_id, Reservation.released_at.is_(None)]
    if expired_only:
        condition.append(Reservation.heartbeat_at < _expired_before(now))
    rows = await db.execute(
        update(Reservation).where(*condition).values(released_at=now, release_reason=reason)
        .returning(Reservation.holder_kind, Reservation.holder_ref, Reservation.user_id)
        .execution_options(synchronize_session=False)
    )
    return [tuple(row) for row in rows.all()]


async def acquire(
    db: AsyncSession, *, session_id: int, holder_kind: HolderKind, holder_ref: str, user_id: int | None,
    now: datetime, actor: dict[str, Any],
) -> Acquired:
    """Take the pane's writer reservation in one transaction, or raise ``WriterBusy``.

    A reservation without a heartbeat for ``WRITER_TIMEOUT_SECONDS`` is released first. The emergency key
    preempts any live holder (``break_glass``); the takeover is audited and the old holder is displaced.
    """
    session = await _session(db, session_id)
    ended = [(*row, "timeout") for row in await _end_live(db, session_id, now, "timeout", expired_only=True)]
    if holder_kind == "emergency":
        ended += [(*row, "break_glass") for row in await _end_live(db, session_id, now, "break_glass", expired_only=False)]
    reservation = Reservation(supervisor_session_id=session_id, holder_kind=holder_kind, holder_ref=holder_ref,
                              user_id=user_id, acquired_at=now, heartbeat_at=now)
    try:
        async with db.begin_nested():
            db.add(reservation)
    except IntegrityError:
        live = await db.scalar(select(Reservation.holder_kind).where(
            Reservation.supervisor_session_id == session_id, Reservation.released_at.is_(None)))
        await db.rollback()
        raise WriterBusy(live) from None
    for kind, _ref, old_user, reason in ended:
        await _audit_writer(db, "release", session, actor, holder_kind=kind, reason=reason, user_id=old_user)
    await _audit_writer(db, "acquire", session, actor, holder_kind=holder_kind,
                        reason="break_glass" if holder_kind == "emergency" else None, user_id=user_id)
    await db.commit()
    return Acquired(reservation, tuple(ref for _kind, ref, _user, _reason in ended))


async def wait_for_chat(attempt: Callable[[], Awaitable[_Result]]) -> _Result:
    """Repeat ``attempt`` while a chat message holds the pane, for at most ``CHAT_WAIT_SECONDS``.

    Any other holder is refused at once. ``attempt`` must leave no transaction open when it raises ``WriterBusy``.
    """
    deadline = _clock() + CHAT_WAIT_SECONDS
    while True:
        try:
            return await attempt()
        except WriterBusy as busy:
            remaining = deadline - _clock()
            if busy.kind not in ("chat", None) or remaining <= 0:
                raise
        await _pause(min(CHAT_RETRY_SECONDS, remaining))


async def is_live(db: AsyncSession, reservation_id: int, *, holder_ref: str, now: datetime) -> bool:
    """Not released, and its heartbeat is younger than ``WRITER_TIMEOUT_SECONDS``. Renews nothing."""
    return await db.scalar(select(Reservation.id).where(
        Reservation.id == reservation_id, Reservation.holder_ref == holder_ref,
        Reservation.released_at.is_(None), Reservation.heartbeat_at >= _expired_before(now),
    )) is not None


async def other_terminal_is_typing(db: AsyncSession, *, session_id: int, holder_ref: str, now: datetime) -> bool:
    """An advisory read for the Type button. It grants no writer reservation."""
    return await db.scalar(select(Reservation.id).where(
        Reservation.supervisor_session_id == session_id, Reservation.holder_kind == "terminal",
        Reservation.holder_ref != holder_ref, Reservation.released_at.is_(None),
        Reservation.heartbeat_at >= _expired_before(now),
    )) is not None


async def hold(
    db: AsyncSession, reservation_id: int, *, holder_ref: str, now: datetime, typing: bool = False,
) -> bool:
    """Renew the reservation in one statement. False when it was released, expired or taken over.

    ``typing`` is for the input of a terminal (#3562). A current read checks the same conditions, and a terminal's
    heartbeat is saved only when it is ``TYPING_SAVE_SECONDS`` old. Every other holder and every other use save it.
    """
    live = (Reservation.id == reservation_id, Reservation.holder_ref == holder_ref,
            Reservation.released_at.is_(None), Reservation.heartbeat_at >= _expired_before(now))
    if typing:
        await db.commit()  # the read has a transaction of its own: it cannot see an earlier snapshot
        row = (await db.execute(select(Reservation.holder_kind, Reservation.heartbeat_at).where(*live))).one_or_none()
        await db.commit()  # and it ends here: after a read in one transaction an UPDATE can fail on SQLite (#3616)
        if row is None:
            return False
        age = now - row.heartbeat_at  # below zero after the clock was set back
        if row.holder_kind == "terminal" and timedelta() <= age < timedelta(seconds=TYPING_SAVE_SECONDS):
            return True
    result = await db.execute(
        update(Reservation).where(*live).values(heartbeat_at=now).execution_options(synchronize_session=False)
    )
    await db.commit()
    return result.rowcount == 1


async def release(
    db: AsyncSession, reservation_id: int, *, holder_ref: str, reason: ReleaseReason, now: datetime,
    actor: dict[str, Any],
) -> None:
    await _release(db, Reservation.id == reservation_id, holder_ref=holder_ref, reason=reason, now=now, actor=actor)


async def release_ref(
    db: AsyncSession, session_id: int, *, holder_ref: str, reason: ReleaseReason, now: datetime, actor: dict[str, Any],
) -> None:
    """Release by reference, also when the caller was interrupted after the commit and never got the row."""
    await _release(db, Reservation.supervisor_session_id == session_id, holder_ref=holder_ref, reason=reason, now=now,
                   actor=actor)


async def _release(
    db: AsyncSession, which: ColumnElement[bool], *, holder_ref: str, reason: ReleaseReason, now: datetime,
    actor: dict[str, Any],
) -> None:
    row = (await db.execute(
        update(Reservation).where(
            which, Reservation.holder_ref == holder_ref, Reservation.released_at.is_(None),
        ).values(released_at=now, release_reason=reason)
        .returning(Reservation.supervisor_session_id, Reservation.holder_kind, Reservation.user_id)
        .execution_options(synchronize_session=False)
    )).one_or_none()
    if row is not None:
        await _audit_writer(db, "release", await _session(db, row[0]), actor, holder_kind=row[1], reason=reason,
                            user_id=row[2])
    await db.commit()


async def release_for_session(
    db: AsyncSession, session: SupervisorSession, *, now: datetime, actor: dict[str, Any],
) -> None:
    """End the session's live writer with ``session_ended`` inside the caller's transaction."""
    for kind, _ref, user_id in await _end_live(db, session.id, now, "session_ended", expired_only=False):
        await _audit_writer(db, "release", session, actor, holder_kind=kind, reason="session_ended", user_id=user_id)


async def send_as_writer(
    db: AsyncSession, reservation_id: int, *, holder_ref: str, data: bytes, send: Callable[[bytes], Awaitable[None]],
    now: datetime,
) -> None:
    """The only write path into a Supervisor pane: renew the reservation, then send. Raises ``WriterLost``."""
    if not await hold(db, reservation_id, holder_ref=holder_ref, now=now):
        raise WriterLost()
    await send(data)


async def audit_attach(
    db: AsyncSession, session: SupervisorSession, actor: dict[str, Any], *, user_id: int | None, mode: TerminalMode,
    break_glass: bool,
) -> None:
    await audit.record_event(
        db, event_kind="supervisor_terminal.attach", source="supervisor_sessions", occurred_at=datetime.utcnow(),
        actor=actor, team_preset_id=session.preset_id, scope_id=session.scope_id,
        after_values={"supervisor_session_id": session.id, "user_id": user_id, "terminal_mode": mode,
                      "break_glass": break_glass},
    )


async def audit_detach(
    db: AsyncSession, session: SupervisorSession, actor: dict[str, Any], *, user_id: int | None,
    duration_seconds: float, reason: str,
) -> None:
    await audit.record_event(
        db, event_kind="supervisor_terminal.detach", source="supervisor_sessions", occurred_at=datetime.utcnow(),
        actor=actor, team_preset_id=session.preset_id, scope_id=session.scope_id, sanitized_reason=reason,
        after_values={"supervisor_session_id": session.id, "user_id": user_id,
                      "duration_seconds": round(duration_seconds, 1)},
    )
