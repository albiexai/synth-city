"""A Supervisor's reply goes to its owner's chat, once (v4.7, #2752). Every call goes through the real app and gates."""
import asyncio
import json
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select, update

from app.config import settings
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, ConversationConfirmation, ConversationLink, ConversationMessage, ConversationPart,
    FactoryUser, MailExternalActor, SupervisorSession, TeamDirector, TeamGithubScope,
)
from app.services.agent_mail_service import agent_mail_service
from app.services.conversation import limits, replies
from app.services.conversation.images import StoredImage
from app.services.conversation.split import split
from app.services.conversation.store import add_message
from app.services.supervisor_caller import SESSION_HEADER
from tests import auth_clients as callers
from tests.conversation.conftest import ACTOR, link

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

REPLIES = f"{settings.api_v1_prefix}/conversation/replies"
OTHER_ACTOR = 8
SESSION, OTHER_SESSION = 101, 102
MARK = "zq-synthetic-mark"
ASK = {"kind": "confirmation_request", "action": "publish the release", "target": "v1.2.3"}
MISSING = (404, "conversation_reference_missing")
NOT_BOUND = (403, "supervisor_pane_not_bound")


@pytest_asyncio.fixture
async def app(sessions):
    """Two ordinary Directors, each with a running Supervisor. Links 1 and 2 are the first one's, link 3 the other's."""
    async with sessions.begin() as db:
        await db.execute(update(FactoryUser).values(role="member"))
        db.add(FactoryUser(id=2, display_name="Other owner", role="member"))
        await db.flush()
        db.add(MailExternalActor(id=OTHER_ACTOR, actor_key="other", display_name="Other", token_hash="y"))
        await db.flush()
        for team, actor, owner, session in ((1, ACTOR, 1, SESSION), (2, OTHER_ACTOR, 2, OTHER_SESSION)):
            (await db.get_one(MailExternalActor, actor)).owner_user_id = owner
            db.add(AgentTeamPreset(id=team, name=f"Team {team}", supervisor_actor_id=actor))
            await db.flush()
            db.add_all([TeamDirector(preset_id=team, user_id=owner),
                        TeamGithubScope(id=team, preset_id=team, repo_owner="o", repo_name=f"r{team}", repo_path="/r")])
            await db.flush()
            db.add(SupervisorSession(id=session, actor_id=actor, owner_user_id=owner, preset_id=team, scope_id=team,
                                     provider="codex-cli", state="running", pane_pid=session, pane_proc_start="1",
                                     boot_id="fixture-boot"))
        db.add(link(3, actor_id=OTHER_ACTOR, owner_user_id=2))
    with callers.gated_app(sessions) as gated:
        yield gated


@pytest_asyncio.fixture
async def pane(app, sessions):
    """The first Supervisor, in its own pane."""
    async with sessions() as db, callers.supervisor(app, db, session_id=SESSION) as caller:
        yield caller


async def heard(sessions, state="delivered", link_id=2) -> str:
    """The reference of a new message of the owner."""
    async with sessions.begin() as db:
        message = await add_message(
            db, await db.get_one(ConversationLink, link_id), direction="in", speaker="owner", kind="text", state=state,
            body="synthetic question", now=datetime.utcnow())
        return message.reference


def call(reference=None, **fields) -> dict:
    return {"kind": "unprompted" if reference is None else "final", "body": "Done.", "reference": reference,
            "idempotency_key": "synthetic-key", **fields}


def said(response) -> tuple[int, str]:
    detail = response.json()["detail"]
    return response.status_code, detail["code"] if isinstance(detail, dict) else detail


async def sent(sessions) -> list[tuple[int, str]]:
    """The link and the kind of each message to an owner."""
    async with sessions() as db:
        row = ConversationMessage
        return [tuple(found) for found in (await db.execute(
            select(row.link_id, row.kind).where(row.direction == "out").order_by(row.id))).all()]


async def change(sessions, model, key, **values):
    async with sessions.begin() as db:
        await db.execute(update(model).where(model.id == key).values(**values))


async def choose(sessions, link_id):
    await change(sessions, ConversationLink, link_id, receives_unprompted=True)


async def test_reply_goes_to_the_linked_chat_only(pane, sessions):
    await choose(sessions, 1)
    answer = await pane.post(REPLIES, json=call(await heard(sessions), body="One\x07\r\ntwo\x1b[0m\tthree"))
    assert answer.status_code == 200 and answer.headers["cache-control"] == "no-store", answer.text
    assert await sent(sessions) == [(2, "final")]  # the link of the message, not the chosen one
    async with sessions() as db:
        stored = await db.scalar(select(ConversationMessage).where(ConversationMessage.direction == "out"))
        assert (stored.body, stored.actor_id) == ("One\ntwo[0m\tthree", ACTOR)
        assert answer.json() == {"reply_reference": stored.reference, "state": "queued", "parts_sent": 0,
                                 "parts_total": 1, "failure": None}


async def test_other_supervisors_reference_is_unknown(app, pane, sessions):
    theirs = await heard(sessions, link_id=3)
    for reference in (theirs, "ABCDEF", "abc", "", "\x00" * 6):
        assert said(await pane.post(REPLIES, json=call(reference))) == MISSING
    async with sessions() as db, callers.supervisor(app, db, session_id=OTHER_SESSION) as other:
        assert (await other.post(REPLIES, json=call(theirs))).status_code == 200
    assert await sent(sessions) == [(3, "final")]


@pytest.mark.parametrize("state", ["waiting", "delivering", "failed", "expired"])
async def test_guessed_reference_of_a_waiting_message_is_unknown(pane, sessions, state):
    assert said(await pane.post(REPLIES, json=call(await heard(sessions, state)))) == MISSING
    assert await sent(sessions) == []


async def test_unprompted_uses_the_chosen_chat(pane, sessions):
    assert said(await pane.post(REPLIES, json=call())) == (409, "conversation_no_unprompted_chat")
    await choose(sessions, 1)
    assert (await pane.post(REPLIES, json=call())).status_code == 200
    await change(sessions, ConversationLink, 1, removed_at=datetime.utcnow())
    assert said(await pane.post(REPLIES, json=call(idempotency_key="synthetic-key-2"))) == (
        409, "conversation_no_unprompted_chat")
    assert await sent(sessions) == [(1, "unprompted")]


async def test_removed_link_gets_nothing(pane, sessions):
    reference = await heard(sessions)
    await change(sessions, ConversationLink, 2, removed_at=datetime.utcnow())
    assert said(await pane.post(REPLIES, json=call(reference))) == (409, "conversation_link_removed")
    assert await sent(sessions) == []


async def test_final_marks_answered(pane, sessions):
    for state in ("delivered", "may_not_have_arrived"):
        reference = await heard(sessions, state)
        for kind, expected in (("progress", state), ("final", "answered"), ("final", "answered")):
            key = f"{kind}-{len(await sent(sessions))}-key"
            assert (await pane.post(REPLIES, json=call(reference, kind=kind, idempotency_key=key))).status_code == 200
            async with sessions() as db:
                assert await db.scalar(select(ConversationMessage.state).where(
                    ConversationMessage.reference == reference)) == expected
    assert len(await sent(sessions)) == 6


async def test_repeat_sends_once(pane, sessions):
    reference = await heard(sessions)
    first, second = [await pane.post(REPLIES, json=call(reference)) for _ in range(2)]
    assert first.status_code == second.status_code == 200 and first.json() == second.json()
    assert await sent(sessions) == [(2, "final")]


async def test_the_digest_of_a_reply_never_changes():
    """A repeat can come after an upgrade."""
    assert replies.Reply(kind="final", idempotency_key="synthetic-key", body="Done.", reference="ABC234").digest() == (
        "6b6e4db93d1c515ca8fe28b5a1426c35eeb40c1afb83bc829dfe344ff5cc4600")
    assert replies.Reply(kind="final", idempotency_key="synthetic-key", body="Done.", reference="ABC234", images=(
        StoredImage("synthetic.png", "image/png", 9, "0" * 64),)).digest() == (
            "ce5546ca8210c9d5413c5fba7cc9a0f77a5ceaf3d2e04f611b95906068fb222b")
    assert replies.Reply(kind="final", idempotency_key="synthetic-key", body="Done.", reference="ABC234", images=(
        StoredImage("synthetic.png", "image/png", 9, "0" * 64), StoredImage("synthetic.csv", "text/csv", 9, "1" * 64),
    )).digest() == (
            "e5ad33364931cbe48cd8fff01cd4f9b2e8b927a218b42cb7fc1886e419672117")


async def test_repeat_after_an_hour_sends_nothing(pane, sessions, monkeypatch):
    """Also when the same call would be refused now."""
    reference = await heard(sessions)
    first = await pane.post(REPLIES, json=call(reference))
    async with sessions.begin() as db:
        past = datetime.utcnow() - timedelta(hours=2)
        await db.execute(update(ConversationMessage).values(created_at=past))
        await db.execute(update(ConversationLink).values(removed_at=past))
    monkeypatch.setattr(limits, "REPLY_MAX_PARTS", 0)
    assert (await pane.post(REPLIES, json=call(reference))).json() == first.json()
    assert await sent(sessions) == [(2, "final")]


async def test_state_can_be_read_after_the_last_retry(pane, sessions):
    reference = await heard(sessions)
    fields = call(reference, body="word " * 1_000)
    assert (await pane.post(REPLIES, json=fields)).json()["parts_total"] == 2
    async with sessions.begin() as db:
        await db.execute(update(ConversationPart).values(state="failed"))
        await db.execute(update(ConversationPart).where(ConversationPart.part_no == 1).values(state="sent"))
        await db.execute(update(ConversationMessage).where(ConversationMessage.direction == "out").values(
            state="failed", state_reason="attempts_used"))
    answer = (await pane.post(REPLIES, json=fields)).json()
    assert (answer["state"], answer["parts_sent"], answer["parts_total"], answer["failure"]) == (
        "failed", 1, 2, "attempts_used")


async def test_same_key_with_another_target_is_refused(app, pane, sessions):
    reference = await heard(sessions)
    fields = call(reference, **ASK)
    assert (await pane.post(REPLIES, json=fields)).status_code == 200
    for other in ({"target": "v9"}, {"action": "delete the release"}, {"body": "Other"}, {"reference": None},
                  {"kind": "final", "action": None, "target": None}):
        assert said(await pane.post(REPLIES, json=fields | other)) == (409, "conversation_key_reused")
    assert await sent(sessions) == [(2, "confirmation_request")]
    async with sessions() as db, callers.supervisor(app, db, session_id=OTHER_SESSION) as other:
        # The key belongs to its Supervisor.
        assert (await other.post(REPLIES, json=call(await heard(sessions, link_id=3)))).status_code == 200


async def test_two_equal_calls_at_once_send_once(pane, sessions, monkeypatch):
    """The first call stops directly before the lock. The second one is stored before the first goes on."""
    reference = await heard(sessions)
    lock, at_lock, go = replies.lock_transaction, asyncio.Event(), asyncio.Event()

    async def wait_once(db):
        if not at_lock.is_set():
            at_lock.set()
            await go.wait()
        return await lock(db)

    monkeypatch.setattr(replies, "lock_transaction", wait_once)
    async with asyncio.timeout(20):
        slow = asyncio.create_task(pane.post(REPLIES, json=call(reference)))
        await at_lock.wait()
        fast = await pane.post(REPLIES, json=call(reference))
        go.set()
        assert (await slow).json() == fast.json() and fast.status_code == 200
    assert await sent(sessions) == [(2, "final")]


@pytest.mark.parametrize("model, key, values, refusal", [
    (SupervisorSession, SESSION, {"state": "stopping"}, NOT_BOUND),
    (SupervisorSession, SESSION, {"state": "stopped", "ended_at": datetime(2026, 12, 27)}, NOT_BOUND),
    (ConversationLink, 2, {"removed_at": datetime(2026, 12, 27)}, (409, "conversation_link_removed")),
    (AgentTeamPreset, 1, {"supervisor_actor_id": None}, (409, "conversation_link_removed")),
])
async def test_what_ends_while_the_call_waits_for_the_lock_is_refused(
        pane, sessions, monkeypatch, model, key, values, refusal):
    reference, lock = await heard(sessions), replies.lock_transaction

    async def change_before(db):
        await change(sessions, model, key, **values)
        return await lock(db)

    monkeypatch.setattr(replies, "lock_transaction", change_before)
    assert said(await pane.post(REPLIES, json=call(reference))) == refusal
    assert await sent(sessions) == []


async def test_seventh_unprompted_in_an_hour(pane, sessions):
    await choose(sessions, 1)
    async with sessions.begin() as db:  # neither of these counts
        for link_id, kind, minutes in ((1, "unprompted", 61), (3, "unprompted", 1), (1, "progress", 1)):
            await add_message(db, await db.get_one(ConversationLink, link_id), direction="out", speaker="supervisor",
                              kind=kind, state="sent", now=datetime.utcnow() - timedelta(minutes=minutes))
    for number in range(6):
        fields = call(idempotency_key=f"started-{number}", **(ASK if number % 2 else {}))
        assert (await pane.post(REPLIES, json=fields)).status_code == 200
    for fields in ({}, ASK):
        refused = await pane.post(REPLIES, json=call(**fields))
        assert said(refused) == (429, "conversation_unprompted_limit")
        assert 3_500 < refused.json()["detail"]["retry_after_seconds"] <= 3_600
    # An answer to the owner is never limited, and a repeat is not a new message.
    assert (await pane.post(REPLIES, json=call(await heard(sessions), **ASK))).status_code == 200
    assert (await pane.post(REPLIES, json=call(idempotency_key="started-0"))).status_code == 200


async def test_thirty_first_unprompted_in_a_day(pane, sessions):
    await choose(sessions, 1)
    async with sessions.begin() as db:
        for hours in range(23, 1, -1):
            await add_message(db, await db.get_one(ConversationLink, 1), direction="out", speaker="supervisor",
                              kind="unprompted", state="sent", now=datetime.utcnow() - timedelta(hours=hours))
        for _ in range(limits.UNPROMPTED_PER_DAY - 22):
            await add_message(db, await db.get_one(ConversationLink, 1), direction="out", speaker="supervisor",
                              kind="unprompted", state="sent", now=datetime.utcnow() - timedelta(hours=2))
    refused = await pane.post(REPLIES, json=call())
    assert said(refused) == (429, "conversation_unprompted_limit")
    assert 3_500 < refused.json()["detail"]["retry_after_seconds"] <= 3_600


def body_of(parts: int) -> str:
    """A code block with long marks. Each part repeats them, so it has little room for the text."""
    return next(body for body in ("`" * 1_600 + "\n" + "x" * size for size in range(2_000, 10_000, 20))
                if len(split(body)) == parts)


async def test_more_than_twenty_parts_are_refused(pane, sessions):
    reference = await heard(sessions)
    assert said(await pane.post(REPLIES, json=call(reference, body=body_of(21)))) == (
        422, "conversation_body_too_long")
    async with sessions() as db:
        assert await db.scalar(select(func.count(ConversationPart.id))) == 0
    assert await sent(sessions) == []
    # The part of a request counts.
    assert said(await pane.post(REPLIES, json=call(reference, body=body_of(20), **ASK))) == (
        422, "conversation_body_too_long")
    answer = await pane.post(REPLIES, json=call(reference, body=body_of(20)))  # the refused call stored no key
    assert (answer.status_code, answer.json()["parts_total"]) == (200, 20)


async def test_confirmation_is_refused_while_off(pane, sessions, monkeypatch):
    monkeypatch.setattr(replies, "CONFIRMATION_REQUESTS_ON", False)
    fields = call(await heard(sessions), **ASK)
    assert said(await pane.post(REPLIES, json=fields)) == (409, "conversation_confirmation_off")
    assert (await pane.post(REPLIES, json=call(fields["reference"]))).status_code == 200


async def test_another_reply_ends_the_open_request(pane, sessions):
    reference = await heard(sessions)
    assert (await pane.post(REPLIES, json=call(reference, **ASK))).status_code == 200
    assert (await pane.post(REPLIES, json=call(
        reference, kind="progress", idempotency_key="synthetic-key-2"))).status_code == 200
    async with sessions() as db:
        request = await db.scalar(select(ConversationConfirmation))
        assert (request.action, request.target) == (ASK["action"], ASK["target"])
        assert (request.state, request.cancel_reason) == ("cancelled", "later_reply")


async def refused(caller, sessions, expected, **options):
    reference = await heard(sessions)
    assert said(await caller.post(REPLIES, json=call(reference), **options)) == expected
    assert await sent(sessions) == []


async def test_member_session_is_refused(app, sessions):
    async with sessions() as db:
        db.add(AgentTeamSlot(id=1, preset_id=1, display_name="Slot", provider="codex-cli", repo_id="r", repo_path="/r",
                             repo_name="r"))
        await db.commit()
        async with callers.agent(app, db, slot_id=1) as member:
            assert (await member.get(f"{settings.api_v1_prefix}/agent-mail/agent/inbox")).status_code == 200
            await refused(member, sessions, (403, "supervisor_session_required"))


async def test_external_actor_token_is_refused(app, sessions):
    """Also the token of the Supervisor's own actor."""
    token = "synthetic-actor-token"
    await change(sessions, MailExternalActor, ACTOR, token_hash=agent_mail_service.hash_capability_token(token))
    headers = {"Authorization": f"Bearer {token}"}
    async with callers.anonymous(app) as outside:
        me = await outside.get(f"{settings.api_v1_prefix}/external/agent-mail/actors/me", headers=headers)
        assert me.status_code == 200, me.text
        await refused(outside, sessions, (403, "supervisor_session_required"), headers=headers)


async def test_browser_user_is_refused(app, sessions):
    async with sessions() as db:
        for person in (callers.member(app, db), callers.director(app, db, 1), callers.admin(app, db),
                       callers.emergency_key(app)):
            async with person as caller:
                await refused(caller, sessions, (403, "supervisor_session_required"))
        async with callers.anonymous(app) as nobody:
            await refused(nobody, sessions, (401, "signin_required"))


@pytest.mark.parametrize("values", [
    {"state": "stopping"}, {"state": "stopped", "ended_at": datetime(2026, 12, 27)}, {"pane_pid": 999}])
async def test_stopped_session_is_refused(pane, sessions, values):
    await change(sessions, SupervisorSession, SESSION, **values)
    await refused(pane, sessions, NOT_BOUND)


async def test_ordinary_directors_supervisor_is_accepted(pane, sessions):
    async with sessions() as db:
        assert (await db.get_one(FactoryUser, 1)).role == "member"
    assert (await pane.post(REPLIES, json=call(await heard(sessions)))).status_code == 200


async def test_supervisor_without_a_team_is_refused(pane, sessions):
    await change(sessions, AgentTeamPreset, 1, supervisor_actor_id=None)
    await refused(pane, sessions, (403, "supervisor_team_not_acting"))


@pytest.mark.parametrize("header", [
    "Authorization", "X-Synth-City-Operator-Token", "X-Synth-City-User-Session", "X-Synth-City-Session-Token"])
async def test_mixed_credentials_are_refused(pane, sessions, header):
    assert SESSION_HEADER in {name.title() for name in pane.headers}
    await refused(pane, sessions, (400, "supervisor_mixed_credentials"), headers={header: "fixture"})


@pytest.mark.parametrize("fields, expected", [
    ({"body": MARK * 2_000}, (422, "conversation_body_too_long")),
    ({"body": MARK * 20_000}, (413, "conversation_request_invalid")),
    ({"body": "\x07 \n"}, (422, "conversation_body_empty")),
    ({"body": [MARK]}, (400, "conversation_request_invalid")),
    ({"body": None}, (400, "conversation_request_invalid")),
    ({"kind": MARK}, (400, "conversation_request_invalid")),
    ({"kind": {MARK: 1}}, (400, "conversation_request_invalid")),
    ({"idempotency_key": f"{MARK}!"}, (422, "conversation_key_invalid")),
    ({"idempotency_key": MARK * 9}, (422, "conversation_key_invalid")),
    ({"idempotency_key": "short"}, (422, "conversation_key_invalid")),
    ({"idempotency_key": 12345678}, (400, "conversation_request_invalid")),
    ({"reference": MARK}, MISSING),
    ({"reference": [MARK]}, (400, "conversation_request_invalid")),
    ({"reference": None}, (422, "conversation_reference_required")),
    ({"kind": "unprompted", "body": MARK}, (422, "conversation_reference_not_allowed")),
    ({"action": MARK}, (400, "conversation_request_invalid")),
    ({"target": MARK}, (400, "conversation_request_invalid")),
    ({"kind": "confirmation_request", "action": MARK + "\n", "target": "x"}, (422, "conversation_action_invalid")),
    ({"kind": "confirmation_request", "action": "x", "target": MARK * 20}, (422, "conversation_target_invalid")),
    ({"kind": "confirmation_request", "body": MARK}, (422, "conversation_action_invalid")),
    ({MARK: MARK}, (400, "conversation_request_invalid")),
])
async def test_no_refusal_repeats_the_input(pane, sessions, caplog, fields, expected):
    answer = await pane.post(REPLIES, json=call(await heard(sessions)) | fields)
    assert said(answer) == expected
    assert MARK not in answer.text + caplog.text and await sent(sessions) == []


@pytest.mark.parametrize("content", [
    b"", b"\xff", f'{{"body": "{MARK}'.encode(), json.dumps([MARK]).encode(), b"[" * 100_000, b"1" * 5_000])
async def test_broken_json_is_not_repeated(pane, content, caplog):
    answer = await pane.post(REPLIES, content=content)
    assert said(answer) == (400, "conversation_request_invalid")
    assert MARK not in answer.text + caplog.text
