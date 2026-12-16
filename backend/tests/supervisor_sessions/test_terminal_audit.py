"""#2374 (S5a-2): Supervisor terminal access is audited, and its contents never are."""
# ruff: noqa: F811  (`env` is the shared pytest fixture imported from the reservation tests)

from datetime import timedelta
import logging

import pytest
from sqlalchemy import select

from app.models.database import FactoryAuditEvent, SupervisorSession
from app.services.supervisor_sessions import writer
from tests.supervisor_sessions.test_writer_reservation import ACTOR, T0, env as env, take  # noqa: F401 (env is a fixture)

pytestmark = pytest.mark.asyncio


async def events(env, prefix):
    async with env.sessions() as db:
        return [(row.event_kind, row.sanitized_reason, row.after_values) for row in (await db.scalars(
            select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind.like(f"{prefix}%"))
            .order_by(FactoryAuditEvent.id))).all()]


async def test_writer_events_carry_their_fields(env):
    first = await take(env, "tab-a")
    async with env.sessions() as db:
        await writer.release(db, first.reservation.id, holder_ref="tab-a", reason="detach", now=T0, actor=ACTOR)
    fields = {"supervisor_session_id": 1, "holder_kind": "terminal", "user_id": 1}
    assert await events(env, "supervisor_writer.") == [
        ("supervisor_writer.acquire", None, fields), ("supervisor_writer.release", "detach", fields),
    ]


async def test_attach_and_detach_carry_their_fields(env):
    async with env.sessions() as db:
        session = await db.get(SupervisorSession, 1)
        await writer.audit_attach(db, session, ACTOR, user_id=1, mode="watch", break_glass=False)
        await writer.audit_detach(db, session, ACTOR, user_id=1, duration_seconds=12.34, reason="disconnect")
        await db.commit()
    assert await events(env, "supervisor_terminal.") == [
        ("supervisor_terminal.attach", None,
         {"supervisor_session_id": 1, "user_id": 1, "terminal_mode": "watch", "break_glass": False}),
        ("supervisor_terminal.detach", "disconnect",
         {"supervisor_session_id": 1, "user_id": 1, "duration_seconds": 12.3}),
    ]


async def test_console_contents_reach_no_audit_row_and_no_log(env, caplog):
    marker = b"S5A2-CONSOLE-MARKER-4f1c"
    caplog.set_level(logging.DEBUG)
    first = await take(env, "tab-a")
    async with env.sessions() as db:
        await writer.send_as_writer(db, first.reservation.id, holder_ref="tab-a", data=marker, send=env.send,
                                    now=T0 + timedelta(seconds=1))
        session = await db.get(SupervisorSession, 1)
        await writer.audit_attach(db, session, ACTOR, user_id=1, mode="type", break_glass=False)
        await writer.audit_detach(db, session, ACTOR, user_id=1, duration_seconds=1.0, reason="detach")
        await db.commit()
        await writer.release(db, first.reservation.id, holder_ref="tab-a", reason="done", now=T0, actor=ACTOR)
        audited = [{column.name: getattr(row, column.name) for column in FactoryAuditEvent.__table__.columns}
                   for row in (await db.scalars(select(FactoryAuditEvent))).all()]
    assert env.sent == [marker] and len(audited) == 4
    assert marker.decode() not in repr(audited)
    assert marker.decode() not in caplog.text
