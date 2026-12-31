"""The owner's "yes" can be used once, by the Supervisor that asked (v4.7, #2754). Claims go through the real app."""
import asyncio
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, ConversationConfirmation, ConversationLink, ConversationMessage, SupervisorSession,
)
from app.services import factory_audit_service as audit
from app.services.conversation import claims, intake, links, signals, worker
from app.services.conversation.store import add_message
from app.services.conversation.worker import ConversationWorker
from tests import auth_clients as callers
from tests.conversation.test_replies import (
    MARK, NOT_BOUND, OTHER_SESSION, SESSION, app as app, change, pane as pane, said,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

ACTION = {"action": "publish the release", "target": "v1.2.3"}
MINUTE = timedelta(minutes=1)
RESTARTED = ("cancelled", "controller_restart")
MISSING = (404, "conversation_confirmation_missing")
OPEN, CLAIMED, CANCELLED, OLD = (
    (409, f"conversation_confirmation_{code}") for code in ("open", "claimed", "cancelled", "old"))


def url(reference: str) -> str:
    return f"{settings.api_v1_prefix}/conversation/confirmations/{reference}/claim"


async def answered(sessions, state="confirmed", *, age=MINUTE, link_id=2, now=None, **columns) -> str:
    """The reference of a request. The owner said "yes" this long ago, two minutes after it."""
    yes_at = (now or datetime.utcnow()) - age
    async with sessions.begin() as db:
        link = await db.get_one(ConversationLink, link_id)
        request = await add_message(db, link, direction="out", speaker="supervisor", kind="confirmation_request",
                                    state="sent", body="Synthetic request", now=yes_at - 2 * MINUTE)
        yes = await add_message(db, link, direction="in", speaker="owner", kind="text", state="delivered", body="yes",
                                sent_at=yes_at, now=yes_at)
        db.add(ConversationConfirmation(**{
            "message_id": request.id, "state": state, **ACTION, "created_at": request.created_at,
            "fully_sent_at": request.created_at, "answer_message_id": yes.id, "confirmed_at": yes_at, **columns}))
        return request.reference


async def stored(sessions, reference: str) -> ConversationConfirmation:
    async with sessions() as db:
        row = ConversationConfirmation
        return (await db.scalars(select(row).join(ConversationMessage, ConversationMessage.id == row.message_id).where(
            ConversationMessage.reference == reference))).one()


async def ended(sessions, reference: str) -> tuple[str, str | None]:
    row = await stored(sessions, reference)
    return row.state, row.cancel_reason


async def told(sessions) -> list[str]:
    async with sessions() as db:
        row = ConversationMessage
        return [text.split(",")[0] for text in await db.scalars(select(row.body).where(row.kind == "notice"))]


async def restart(sessions):
    """A new controller. Only the database is left."""
    await sessions.kw["bind"].dispose()
    await ConversationWorker(sessions).recover()


async def test_claim_twice(pane, sessions):
    reference = await answered(sessions)
    first, second = [await pane.post(url(reference)) for _ in range(2)]
    row = await stored(sessions, reference)
    assert first.status_code == 200 and first.headers["cache-control"] == "no-store", first.text
    assert first.json() == {**ACTION, "confirmed_at": row.confirmed_at.isoformat()}
    assert said(second) == CLAIMED
    assert (row.state, row.claimed_session_id) == ("claimed", SESSION) and row.claimed_at > row.confirmed_at


async def test_two_claims_at_once(pane, sessions, monkeypatch):
    """The first claim stops directly before its UPDATE. The second one is at the lock before the first goes on."""
    reference = await answered(sessions)
    look, lock = claims.resolve_link, claims.lock_transaction
    before_update, at_lock, go = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def look_and_wait_once(*args, **options):
        target = await look(*args, **options)
        if not before_update.is_set():
            before_update.set()
            await go.wait()
        return target

    async def note_the_second(db):
        if before_update.is_set():
            at_lock.set()
        return await lock(db)

    monkeypatch.setattr(claims, "resolve_link", look_and_wait_once)
    monkeypatch.setattr(claims, "lock_transaction", note_the_second)
    async with asyncio.timeout(20):
        first = asyncio.create_task(pane.post(url(reference)))
        await before_update.wait()
        second = asyncio.create_task(pane.post(url(reference)))
        await at_lock.wait()
        go.set()
        assert (await first).status_code == 200 and said(await second) == CLAIMED


async def test_restart_ends_each_request_that_is_not_claimed(pane, sessions):
    """The owner is told once, and only about the "yes". What was claimed stays claimed."""
    used = await answered(sessions)
    assert (await pane.post(url(used))).status_code == 200
    unclaimed = [await answered(sessions), *[
        await answered(sessions, state, confirmed_at=None) for state in ("sending", "open", "reserved")]]
    for _ in range(2):
        await restart(sessions)
        assert [await ended(sessions, reference) for reference in unclaimed] == [RESTARTED] * 4
        assert await ended(sessions, used) == ("claimed", None)
        assert await told(sessions) == ["Synth City: The factory restarted"]
    assert [said(await pane.post(url(reference))) for reference in (*unclaimed, used)] == [CANCELLED] * 4 + [CLAIMED]
    assert (await pane.post(url(await answered(sessions)))).status_code == 200


@pytest.mark.skipif("SYNTH_CITY_TEST_POSTGRES_URL" in os.environ, reason="It restores the file of an SQLite database.")
async def test_yes_that_was_claimed_after_the_backup(pane, sessions, tmp_path):
    """After the restore it is a "yes" that nobody has used."""
    def copy(source, target):
        with closing(sqlite3.connect(tmp_path / source)) as old, closing(sqlite3.connect(tmp_path / target)) as new:
            old.backup(new)

    reference = await answered(sessions)
    copy("chat.db", "backup.db")
    assert (await pane.post(url(reference))).status_code == 200
    await sessions.kw["bind"].dispose()
    copy("backup.db", "chat.db")
    assert await ended(sessions, reference) == ("confirmed", None)
    await restart(sessions)
    assert said(await pane.post(url(reference))) == CANCELLED
    assert await ended(sessions, reference) == RESTARTED


async def test_old_requests_end_before_the_channels_start(sessions, monkeypatch):
    """The body of the lifespan is where the caller starts them. No request of the app is answered before it."""
    reference = await answered(sessions)
    monkeypatch.setattr(signals, "_wake", {})
    async with worker.conversation_lifespan(sessions, {}):
        assert await ended(sessions, reference) == RESTARTED


@pytest.mark.parametrize("fails", ["the look", "one request"])
async def test_no_claim_until_every_old_request_has_ended(pane, sessions, monkeypatch, caplog, fails):
    """The controller starts, and the sweep repeats what failed. After that, a new "yes" counts."""
    used, first, second = [await answered(sessions, state) for state in ("claimed", "confirmed", "confirmed")]
    name, times = {"the look": ("_unclaimed", 1), "one request": ("move", 2)}[fails]  # with its notice, and alone
    works, calls = getattr(claims, name), []

    async def fails_at_first(*args, **options):
        calls.append(name)
        if len(calls) <= times:
            raise OperationalError("UPDATE", {"action": MARK}, RuntimeError(MARK))
        return await works(*args, **options)

    monkeypatch.setattr(signals, "_wake", {})
    monkeypatch.setattr(claims, "_old_requests_left", False)
    with monkeypatch.context() as patch:
        patch.setattr(claims, name, fails_at_first)
        async with worker.conversation_lifespan(sessions, {}):
            assert await ended(sessions, first) == ("confirmed", None)
            assert await ended(sessions, second) == (RESTARTED if fails == "one request" else ("confirmed", None))
            new = await answered(sessions)
            assert [said(await pane.post(url(reference))) for reference in (first, second, new, used)] == [
                CANCELLED] * 3 + [CLAIMED]
    await ConversationWorker(sessions).sweep()
    assert [await ended(sessions, reference) for reference in (first, second, new)] == [RESTARTED] * 3
    new = await answered(sessions)
    await ConversationWorker(sessions).sweep()
    assert (await pane.post(url(new))).status_code == 200
    assert "OperationalError" in caplog.text and MARK not in caplog.text


async def test_old_requests_end_also_when_the_deliveries_do_not(sessions, monkeypatch):
    reference, old = await answered(sessions), ConversationWorker(sessions)

    async def fails(_before):
        raise RuntimeError(MARK)

    monkeypatch.setattr(old, "_end_abandoned", fails)
    with pytest.raises(RuntimeError, match=MARK):
        await old.recover()
    assert await ended(sessions, reference) == RESTARTED


async def test_failed_notice_does_not_keep_an_old_yes(pane, sessions, monkeypatch, caplog):
    reference = await answered(sessions)

    async def fails(*_args, **_options):
        raise RuntimeError(MARK)

    with monkeypatch.context() as patch:
        patch.setattr(claims, "notify", fails)
        await restart(sessions)
    assert (await ended(sessions, reference), await told(sessions)) == (RESTARTED, [])
    assert "RuntimeError" in caplog.text and MARK not in caplog.text
    assert (await pane.post(url(await answered(sessions)))).status_code == 200


async def test_claim_by_another_supervisor(app, pane, sessions):
    reference = await answered(sessions)
    async with sessions() as db, callers.supervisor(app, db, session_id=OTHER_SESSION) as other:
        assert said(await other.post(url(reference))) == MISSING
        assert (await other.post(url(await answered(sessions, link_id=3)))).status_code == 200
    assert (await pane.post(url(reference))).status_code == 200


async def test_claim_after_link_removed(pane, sessions):
    """Also when the row was not cancelled with its link."""
    removed, only_the_link, used = [await answered(sessions, link_id=number) for number in (1, 2, 2)]
    assert (await pane.post(url(used))).status_code == 200
    async with sessions.begin() as db:
        await links.remove_link(db, 1, reason="owner", now=datetime.utcnow(),
                                recording_actor=audit.derive_actor(actor_kind="system"))
    await change(sessions, ConversationLink, 2, removed_at=datetime.utcnow())
    assert [said(await pane.post(url(reference))) for reference in (removed, only_the_link, used)] == [
        CANCELLED, CANCELLED, CLAIMED]
    assert await ended(sessions, removed) == ("cancelled", "link_removed")
    assert await ended(sessions, only_the_link) == ("confirmed", None)


@pytest.mark.parametrize("model, key, values, refusal", [
    (SupervisorSession, SESSION, {"state": "stopping"}, NOT_BOUND),
    (ConversationLink, 2, {"removed_at": datetime(2026, 12, 27)}, CANCELLED),
    (AgentTeamPreset, 1, {"supervisor_actor_id": None}, CANCELLED),
], ids=["session", "link", "team"])
async def test_what_ends_while_the_claim_waits_for_the_lock(pane, sessions, monkeypatch, model, key, values, refusal):
    reference, lock = await answered(sessions), claims.lock_transaction

    async def change_before(db):
        await change(sessions, model, key, **values)
        return await lock(db)

    monkeypatch.setattr(claims, "lock_transaction", change_before)
    assert said(await pane.post(url(reference))) == refusal
    assert await ended(sessions, reference) == ("confirmed", None)


async def test_claim_after_a_late_earlier_message(pane, sessions):
    """It arrives after the "yes", but the owner sent it before."""
    reference = await answered(sessions)
    now = datetime.utcnow()
    async with sessions() as db:
        assert await intake.receive(db, intake.InboundEvent(
            channel="slack", account_key="T1:A1", chat_key="D2", sender_key="U1", sender_alt_key=None,
            external_message_id="late", sent_at=now - 2 * MINUTE, content_kind="text", entry_method="typed",
            text="synthetic doubt"), now=now) == "stored"
    assert said(await pane.post(url(reference))) == CANCELLED
    assert await ended(sessions, reference) == ("cancelled", "late_message")


async def test_claim_before_the_yes(pane, sessions):
    for state in ("sending", "open", "reserved"):
        reference = await answered(sessions, state, confirmed_at=None)
        assert said(await pane.post(url(reference))) == OPEN
        assert await ended(sessions, reference) == (state, None)


async def test_claim_after_thirty_one_minutes(pane, sessions):
    old, in_time = [await answered(sessions, age=minutes * MINUTE) for minutes in (31, 29)]
    assert said(await pane.post(url(old))) == OLD
    assert (await pane.post(url(in_time))).status_code == 200
    await ConversationWorker(sessions).sweep()
    assert await ended(sessions, old) == ("cancelled", "expired")
    assert said(await pane.post(url(old))) == OLD


async def test_owner_is_told_once_when_it_expires(sessions, app, monkeypatch, caplog):
    now, notify = datetime.utcnow(), claims.notify
    late, last_moment, used = [await answered(sessions, state, age=age, now=now) for state, age in (
        ("confirmed", 31 * MINUTE), ("confirmed", 30 * MINUTE), ("claimed", 31 * MINUTE))]
    worker = ConversationWorker(sessions, clock=lambda: now)

    async def fails(*_args, **_options):
        raise RuntimeError(MARK)

    monkeypatch.setattr(claims, "notify", fails)
    await worker.sweep()  # Without the notice the "yes" stays, and the next sweep tries again.
    assert (await ended(sessions, late), await told(sessions)) == (("confirmed", None), [])
    assert "RuntimeError" in caplog.text and MARK not in caplog.text
    monkeypatch.setattr(claims, "notify", notify)
    for _ in range(2):
        await worker.sweep()
        assert [await ended(sessions, reference) for reference in (late, last_moment, used)] == [
            ("cancelled", "expired"), ("confirmed", None), ("claimed", None)]
        assert await told(sessions) == ["Synth City: You said yes"]


async def test_a_claim_that_was_not_stored_is_not_answered(pane, sessions, monkeypatch):
    reference, commit = await answered(sessions), AsyncSession.commit

    async def fails(_self):
        raise OperationalError("COMMIT", {}, Exception("database is locked"))

    monkeypatch.setattr(AsyncSession, "commit", fails)
    lost = await pane.post(url(reference))
    monkeypatch.setattr(AsyncSession, "commit", commit)
    assert lost.status_code == 503 and ACTION["action"] not in lost.text
    assert (await pane.post(url(reference))).status_code == 200


async def test_no_other_caller_can_claim(app, sessions):
    reference = await answered(sessions)
    async with sessions() as db:
        db.add(AgentTeamSlot(id=1, preset_id=1, display_name="Slot", provider="codex-cli", repo_id="r", repo_path="/r",
                             repo_name="r"))
        await db.commit()
        for person, expected in (
                (callers.anonymous(app), (401, "signin_required")),
                *((person, (403, "supervisor_session_required")) for person in (
                    callers.member(app, db), callers.director(app, db, 1), callers.admin(app, db),
                    callers.emergency_key(app), callers.agent(app, db, slot_id=1)))):
            async with person as caller:
                assert said(await caller.post(url(reference))) == expected
    assert await ended(sessions, reference) == ("confirmed", None)


async def test_a_refusal_does_not_repeat_the_reference(pane, sessions, caplog):
    reference = await answered(sessions)
    for guess in (MARK, "ABCDEF", reference.lower() + "x", "%00" * 6):
        answer = await pane.post(url(guess))
        assert said(answer) == MISSING and guess not in answer.text
    assert MARK not in caplog.text
