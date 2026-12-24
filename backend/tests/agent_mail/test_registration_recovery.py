"""#2777: a registration whose reply was lost can be repeated, only by the process that made it.

Requests run on their own database sessions against a file, and the process table is a fake.
"""
import asyncio

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

from app.api.v1 import agent_mail as agent_mail_routes
from app.database import Base
from app.models.base import configure_sqlite_connection
from app.models.database import AgentPaneBinding, AgentTeamSlot, MailAgentSession, MailTeamMember
from app.services import supervisor_caller
from app.services.agent_mail_service import agent_mail_service
from app.services.agent_status_service import agent_status_service
from app.services.user_sessions import signin_enabled
from app.utils import peer_process
from app.utils.peer_process import PeerPane
from tests.auth_clients import anonymous, gated_app
from tests.agent_mail.test_capability_tokens import other_slot as other_slot, slot as slot, team_slots as team_slots

PROPOSED = "X-Synth-City-Proposed-Session-Token"
TOKEN = "X-Synth-City-Session-Token"
# Fixture values with the shape of a 256-bit value. They are not secrets.
VALUE, OTHER_VALUE = "a" * 43, "b" * 43
REGISTER = "/api/v1/agent-mail/agent/register"
PANE_HEADER = "x-test-pane"


@pytest_asyncio.fixture
async def maker(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'mail.db'}")
    event.listen(engine.sync_engine, "connect", lambda connection, _: configure_sqlite_connection(connection))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def db(maker):  # The shared team fixtures seed the same file.
    async with maker() as session:
        yield session


@pytest.fixture(autouse=True)
def controller_memory(monkeypatch):
    monkeypatch.setattr(agent_mail_service, "_registration_proofs", {})
    monkeypatch.setattr(agent_mail_service, "_refused_registrations", {})


class Host:
    """The panes and processes the controller can see. Each pane has a Mail server and one other child."""

    def __init__(self):
        self.starts, self.panes = {}, {}
        for index in range(8):
            pane_pid = 3000 + index * 10
            # Both children started in the same tick, so only the process id tells them apart.
            self.starts.update({pane_pid: "111", pane_pid + 1: "500", pane_pid + 2: "500"})
            self.panes[f"mail-{index}"] = PeerPane(pane_pid, "111", f"team:0.{index}", peer_pid=pane_pid + 1)
            self.panes[f"child-{index}"] = PeerPane(pane_pid, "111", f"team:0.{index}", peer_pid=pane_pid + 2)


@pytest.fixture
def host(monkeypatch):
    value = Host()
    monkeypatch.setattr(peer_process, "read_proc_stat",
                        lambda pid: (1, value.starts[pid]) if pid in value.starts else None)
    monkeypatch.setattr(peer_process, "pane_is_alive",
                        lambda pid, start: value.starts.get(pid) == start)
    monkeypatch.setattr(agent_mail_routes, "resolve_request_pane",
                        lambda request: value.panes.get(request.headers.get(PANE_HEADER, "mail-0")))
    return value


@pytest_asyncio.fixture
async def client(maker):
    """Registration is open: the caller shows nothing but the headers each request adds."""
    with gated_app(maker) as app:
        async with anonymous(app) as http:
            yield http


async def bind(db, slot, index=0):
    db.add(AgentPaneBinding(pane_pid=3000 + index * 10, pane_proc_start="111", slot_id=slot.id,
                            preset_id=slot.preset_id))
    await db.commit()


def body(slot, session_key="mcp:lost"):
    return {"source": "mcp", "provider": slot.provider, "cwd": slot.repo_path, "session_key": session_key,
            "team_slot_id": slot.id, "team_preset_id": slot.preset_id}


async def register(client, payload, *, proposed=None, token=None, pane="mail-0"):
    headers = {PANE_HEADER: pane}
    if proposed is not None:
        headers[PROPOSED] = proposed
    if token is not None:
        headers[TOKEN] = token
    return await client.post(REGISTER, json=payload, headers=headers)


async def stored_sessions(maker):
    async with maker() as db:
        return [(row.session_key, row.member_id, row.capability_token_hash, row.bound_pane_pid)
                for row in await db.scalars(select(MailAgentSession).order_by(MailAgentSession.id))]


@pytest.mark.asyncio
async def test_a_lost_reply_is_repeated_by_the_same_process(client, db, maker, host, slot):
    assert signin_enabled()  # New test files run with sign-in required (#2651).
    await bind(db, slot)
    lost = await register(client, body(slot), proposed=VALUE)  # The agent never reads this reply.
    repeat = await register(client, body(slot), proposed=VALUE)

    assert repeat.status_code == 200, repeat.text
    assert repeat.json()["capability_token"] == VALUE
    assert repeat.json()["session"]["id"] == lost.json()["session"]["id"]
    assert repeat.json()["member"]["id"] == lost.json()["member"]["id"]
    assert [row[2] for row in await stored_sessions(maker)] == [agent_mail_service.hash_capability_token(VALUE)]
    inbox = await client.get("/api/v1/agent-mail/agent/inbox", headers={TOKEN: VALUE})
    assert inbox.status_code == 200, inbox.text
    ordinary = await register(client, body(slot), token=VALUE)
    assert (ordinary.status_code, ordinary.json()["capability_token"]) == (200, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("headers,pane,start,status,detail,warning", [
    ({}, "mail-0", "500", 409, "token_required_for_rebind", "mail_token_missing"),
    ({"proposed": OTHER_VALUE}, "mail-0", "500", 401, "session_token_invalid", "mail_token_missing"),
    # Another process says nothing about the member: its own Mail server is the one on record.
    ({}, "child-0", "500", 409, "token_required_for_rebind", None),
    ({"proposed": VALUE}, "child-0", "500", 401, "session_token_stale", None),
    ({"token": VALUE}, "child-0", "500", 401, "session_token_stale", None),
    ({"proposed": VALUE}, "mail-0", "501", 401, "session_token_stale", None),
], ids=["no value", "another value", "another child", "copy in another child", "copy as the token",
        "reused process id"])
async def test_another_process_is_refused_before_and_after_recovery(
    client, db, maker, host, slot, headers, pane, start, status, detail, warning,
):
    await bind(db, slot)
    await register(client, body(slot), proposed=VALUE)
    before = await stored_sessions(maker)

    for recovered in (False, True):
        if recovered:
            assert (await register(client, body(slot), proposed=VALUE)).status_code == 200
        host.starts[3001] = start
        refused = await register(client, body(slot), pane=pane, **headers)
        marked = await warning_of(maker, slot)
        host.starts[3001] = "500"
        assert marked == warning

        assert (refused.status_code, refused.json()["detail"]) == (status, detail)
        assert "capability_token" not in refused.text
        assert await stored_sessions(maker) == before


@pytest.mark.asyncio
async def test_a_value_that_another_session_holds_is_refused(client, db, maker, host, slot, other_slot):
    await bind(db, slot)
    await bind(db, other_slot, 1)
    assert (await register(client, body(slot), proposed=VALUE)).status_code == 200

    copy = await register(client, body(other_slot, "mcp:copy"), proposed=VALUE, pane="mail-1")

    assert (copy.status_code, copy.json()["detail"]) == (401, "session_token_invalid")
    assert [row[0] for row in await stored_sessions(maker)] == ["mcp:lost"]


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [
    {"proposed": "short"}, {"proposed": "a" * 42 + " "}, {"proposed": VALUE, "token": VALUE},
], ids=["short", "not the alphabet", "both credentials"])
async def test_an_unusable_proposal_registers_nothing(client, db, maker, host, slot, headers):
    await bind(db, slot)

    refused = await register(client, body(slot), **headers)

    assert (refused.status_code, refused.json()["detail"]) == (401, "session_token_invalid")
    assert await stored_sessions(maker) == []


async def wake(maker, slot):
    async with maker() as db:
        member = await db.scalar(select(MailTeamMember).where(MailTeamMember.team_slot_id == slot.id))
        status = (await agent_status_service.for_members(db, [member], activities={}))[member.id]
        return status.wake_state, status.wake_reason


async def warning_of(maker, slot):
    reason = (await wake(maker, slot))[1]
    return reason if reason and reason.startswith("mail_") else None


@pytest.mark.asyncio
async def test_after_a_restart_recovery_is_refused_and_the_member_shows_no_mail(client, db, maker, host, slot):
    await bind(db, slot)
    await register(client, body(slot), proposed=VALUE)
    agent_mail_service._registration_proofs.clear()  # What a controller restart does.

    refused = await register(client, body(slot), proposed=VALUE)

    assert (refused.status_code, refused.json()["detail"]) == (409, "token_required_for_rebind")
    assert await wake(maker, slot) == ("cannot_wake", "mail_token_missing")
    # A dead pane takes the finding with it.
    host.starts[3000] = "112"
    assert (await wake(maker, slot))[1] != "mail_token_missing"


@pytest.mark.asyncio
@pytest.mark.parametrize("absent", ["old Mail server", "unreadable start", "restart"])
async def test_a_warning_without_a_process_record_lasts_until_registration(client, db, maker, host, slot, absent):
    await bind(db, slot)
    if absent == "unreadable start":
        del host.starts[3001]  # At the first registration only.
    first = await register(client, body(slot), proposed=None if absent == "old Mail server" else VALUE)
    host.starts[3001] = "500"
    if absent == "restart":
        agent_mail_service._registration_proofs.clear()
    token = first.json()["capability_token"]

    assert (await register(client, body(slot), pane="child-0")).status_code == 409  # Not the Mail server.
    assert (await client.get("/api/v1/agent-mail/agent/inbox", headers={TOKEN: token})).status_code == 200
    assert await warning_of(maker, slot) == "mail_token_missing"  # Its text asks to check Mail first.
    assert (await register(client, body(slot), token=token)).status_code == 200
    assert await warning_of(maker, slot) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("headers,warning", [
    ({"proposed": VALUE}, "mail_retry_unverified"),  # It holds no token yet.
    ({"token": VALUE}, None),  # It holds one, so nothing is known to be missing.
], ids=["retry of a lost reply", "holds its token"])
async def test_a_repeat_that_cannot_be_verified_is_not_called_a_missing_token(
    client, db, maker, host, slot, headers, warning,
):
    await bind(db, slot)
    await register(client, body(slot), proposed=VALUE)
    del host.starts[3001]  # The start time of the Mail server's process cannot be read.

    refused = await register(client, body(slot), **headers)

    assert (refused.status_code, refused.json()["detail"]) == (401, "session_token_stale")
    assert await warning_of(maker, slot) == warning


@pytest.mark.asyncio
@pytest.mark.parametrize("session_key,pane", [("mcp:older", "mail-0"), ("mcp:lost", "mail-1")],
                         ids=["an older registration", "another pane"])
async def test_a_refusal_that_is_not_about_the_current_registration_marks_nobody(
    client, db, maker, host, slot, session_key, pane,
):
    await bind(db, slot)
    await bind(db, slot, 1)
    assert (await register(client, body(slot, "mcp:older"), proposed=OTHER_VALUE)).status_code == 200
    assert (await register(client, body(slot), proposed=VALUE)).status_code == 200
    agent_mail_service._registration_proofs.clear()  # No process record narrows it, as after a restart.

    refused = await register(client, body(slot, session_key), pane=pane)

    assert (refused.status_code, refused.json()["detail"]) == (409, "token_required_for_rebind")
    assert await warning_of(maker, slot) is None


@pytest.mark.asyncio
async def test_two_repeats_at_once_leave_one_valid_value(client, db, maker, host, slot):
    await bind(db, slot)
    await register(client, body(slot), proposed=VALUE)

    first, second = await asyncio.gather(*(register(client, body(slot), proposed=VALUE) for _ in range(2)))

    assert [(reply.status_code, reply.json().get("capability_token")) for reply in (first, second)] == [(200, VALUE)] * 2
    assert [row[2] for row in await stored_sessions(maker)] == [agent_mail_service.hash_capability_token(VALUE)]


@pytest.mark.asyncio
async def test_eight_first_registrations_at_once_each_keep_one_value(client, db, maker, host, slot):
    slots = [slot]
    for position in range(2, 9):
        slots.append(AgentTeamSlot(
            preset_id=slot.preset_id, position=position, display_name=f"Agent {position}", provider=slot.provider,
            repo_id=slot.repo_id, repo_path=slot.repo_path, repo_name=slot.repo_name))
    db.add_all(slots[1:])
    await db.commit()
    for index, team_slot in enumerate(slots):
        await bind(db, team_slot, index)
    launches = [(body(team_slot, f"mcp:launch-{index}"), str(index) * 43, f"mail-{index}")
                for index, team_slot in enumerate(slots)]

    for _ in ("first registration", "repeat of a lost reply"):
        replies = await asyncio.gather(*(
            register(client, payload, proposed=value, pane=pane) for payload, value, pane in launches))
        assert [(reply.status_code, reply.json().get("capability_token")) for reply in replies] == [
            (200, value) for _, value, _ in launches]

    assert sorted(row[2] for row in await stored_sessions(maker)) == sorted(
        agent_mail_service.hash_capability_token(value) for _, value, _ in launches)


@pytest.mark.asyncio
async def test_a_supervisor_request_cannot_also_propose_a_mail_value(db, monkeypatch):
    monkeypatch.setattr("app.api.v1.agent_teams._is_loopback_request", lambda request: True)
    monkeypatch.setattr(supervisor_caller, "_is_direct", lambda request: True)
    request = Request({"type": "http", "method": "GET", "path": "/", "state": {}, "headers": [
        (supervisor_caller.SESSION_HEADER.lower().encode(), b"1"), (PROPOSED.lower().encode(), VALUE.encode())]})

    with pytest.raises(HTTPException) as refused:
        await supervisor_caller.resolve_supervisor_caller(request, db)

    assert refused.value.detail == "supervisor_mixed_credentials"
