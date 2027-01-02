"""A "yes" confirms a request when it reaches the Supervisor's terminal, and only then (v4.7, #2755).

The owner's messages come through intake, and the Supervisor's through the reply service. Everything that changes in
the middle of a delivery changes directly before a step of the terminal.
"""
from datetime import timedelta
from functools import partial

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.models.database import ConversationConfirmation, ConversationLink, ConversationMessage, ConversationPart
from app.services.conversation import channels, intake, replies, sender, states, worker
from app.services.conversation.authority import cancel_for
from app.services.supervisor_caller import SupervisorCaller
from tests.conversation.conftest import ACTOR
from tests.conversation.test_worker import IDLE, MAYBE, NOW, PASTED, SENT, WAITS, desk as desk, layout as layout
from tests.supervisor_sessions.test_chat_delivery import PERMISSION
from tests.supervisor_sessions.test_chat_screen import lines_of, rules

pytestmark = pytest.mark.asyncio

CALLER = SupervisorCaller(session_id=1, actor_id=ACTOR, owner_user_id=1, teams=frozenset({1}))
ASKED = SENT - timedelta(minutes=2)
BEFORE_PASTE, BEFORE_ENTER = ("read", 2), ("read", 4)
CONFIRMED = ("The owner confirmed request {}: publish the release — v1.2.3 at abc1234. "
             "Claim it with synth_city_claim_confirmation before you act.")
NOT_CONFIRMED = "This is not a confirmation: {}."


@pytest_asyncio.fixture(autouse=True)
async def chat(desk, monkeypatch):  # noqa: F811
    """The channel is connected, and the terminal shows the label of the text that it got."""
    monkeypatch.setattr(channels, "_connected_since", {"slack": lambda: ASKED - timedelta(minutes=1)})
    await desk.change(ConversationLink, receives_unprompted=ConversationLink.id == 1)
    terminal, show = desk.terminal, desk.terminal.show

    def show_label(name):
        show(name)
        if name == PASTED:
            lines = lines_of("claude-code", PASTED)
            top, bottom = rules(lines)
            label = f"❯\xa0[Pasted text #1 +{texts(desk)[-1].count(chr(10))} lines]"
            terminal.screen = "\n".join([*lines[:top + 1], label, *lines[bottom:]])

    monkeypatch.setattr(terminal, "show", show_label)


def texts(desk) -> list[str]:  # noqa: F811
    return [stdin.decode() for args, stdin in desk.terminal.calls if args[0] == "load-buffer"]


def notes(desk) -> list[str | None]:  # noqa: F811
    """What the factory says about a confirmation in each pasted text, above the owner's words."""
    found = [text.partition("\nThe owner's words:\n")[0].split("\n")[2:] for text in texts(desk)]
    return [note[0] if note else None for note in found]


async def reply(desk, key="synthetic-key", kind="confirmation_request", *, at=ASKED) -> str:  # noqa: F811
    """The Supervisor sends this, and the channel accepts it at once. Returns its reference."""
    asks = {"action": "publish the release", "target": "v1.2.3 at abc1234"} if kind == "confirmation_request" else {}
    async with desk.sessions.begin() as db:
        sent = await replies.send_reply(db, CALLER, replies.Reply(kind, key, "The checks passed.", **asks), now=at)
        waiting = await db.scalars(select(ConversationPart.id).join(
            ConversationMessage, ConversationMessage.id == ConversationPart.message_id).where(
            ConversationMessage.reference == sent.reply_reference, ConversationPart.state == "waiting",
        ).order_by(ConversationPart.part_no))
        for part in waiting.all():
            await db.execute(update(ConversationPart).where(ConversationPart.id == part).values(state="sending"))
            assert await sender.record_sent(db, part, channels.Sent(f"part-{part}", at), now=at)
    return sent.reply_reference


async def say(desk, text="yes", *, sent=SENT, now=SENT, thread_id=None):  # noqa: F811
    async with desk.sessions() as db:
        assert await intake.receive(db, intake.InboundEvent(
            channel="slack", account_key="T1:A1", chat_key="D1", sender_key="U1", sender_alt_key=None,
            external_message_id=f"owner-{sent:%H%M%S}", sent_at=sent, text=text, content_kind="text",
            entry_method="typed", forwarded=False, edited=False, thread_id=thread_id), now=now) == "stored"


async def requests(desk) -> list[tuple]:  # noqa: F811
    """The state of each request and why it was cancelled."""
    row = ConversationConfirmation
    async with desk.sessions() as db:
        return [tuple(found) for found in (await db.execute(select(row.state, row.cancel_reason).order_by(row.id)))]


async def owners(desk) -> tuple:  # noqa: F811
    """How the owner's first message ended."""
    async with desk.sessions() as db:
        number = await db.scalar(select(ConversationMessage.id).where(
            ConversationMessage.speaker == "owner").order_by(ConversationMessage.id).limit(1))
    return await desk.end(number)


late_message = partial(say, text="Wait, not yet.", sent=SENT - timedelta(minutes=1), now=NOW)


async def test_restart_during_the_delivery_of_a_yes(desk):  # noqa: F811
    """The delivery says why the request ended, and its notice is the only one."""
    await reply(desk)
    await say(desk)
    row = ConversationConfirmation
    async with desk.sessions.begin() as db:
        yes = await db.scalar(select(ConversationMessage).where(ConversationMessage.speaker == "owner"))
        await states.move(db, ConversationMessage, yes.id, from_="waiting", to="delivering", now=NOW)
        await states.move(db, row, 1, from_="open", to="reserved", now=NOW)
        await db.execute(update(row).values(answer_message_id=yes.id))
    await desk.worker.recover()
    assert await owners(desk) == ("may_not_have_arrived", None, MAYBE)
    assert await requests(desk) == [("cancelled", "may_not_have_arrived")]


@pytest.mark.parametrize("thread_id, reason", [
    (None, "it was sent before the request had arrived"),
    ("part-1", "it was written in the thread of another message")])
async def test_new_request_between_reserve_and_paste(desk, thread_id, reason):  # noqa: F811
    """The "yes" was for the older request. It goes back in line, and then it is an ordinary text."""
    await reply(desk)
    await say(desk, thread_id=thread_id)
    desk.terminal.at[BEFORE_PASTE] = partial(reply, desk, "synthetic-key-2", at=NOW)
    await desk.tick()
    assert texts(desk) == [] and await owners(desk) == WAITS
    await desk.tick()
    assert notes(desk) == [NOT_CONFIRMED.format(reason)]
    assert await owners(desk) == ("delivered", None)
    assert await requests(desk) == [("cancelled", "newer_request"), ("open", None)]


async def test_reply_queued_between_reserve_and_paste(desk):  # noqa: F811
    await reply(desk)
    await say(desk)
    desk.terminal.at[BEFORE_PASTE] = partial(reply, desk, "synthetic-key-2", "unprompted", at=NOW)
    await desk.tick()
    assert texts(desk) == [] and await owners(desk) == WAITS
    await desk.tick()
    assert notes(desk) == [NOT_CONFIRMED.format("no confirmation request is open")]
    assert await owners(desk) == ("delivered", None)
    assert await requests(desk) == [("cancelled", "later_reply")]


async def test_late_earlier_message_between_paste_and_enter(desk):  # noqa: F811
    """The text says that the owner confirmed. That is no longer true, so it gets no Enter and is not sent again."""
    reference = await reply(desk)
    await say(desk)
    desk.terminal.at[BEFORE_ENTER] = partial(late_message, desk)
    await desk.tick()
    assert notes(desk) == [CONFIRMED.format(reference)] and "Enter" not in desk.terminal.steps
    assert (await owners(desk))[0] == "may_not_have_arrived"
    assert await requests(desk) == [("cancelled", "late_message")]


async def test_late_earlier_message_while_reserve_waits_for_the_lock(desk, monkeypatch):  # noqa: F811
    """The decision is made under the lock. A look before it would have found nothing in between."""
    await reply(desk)
    await say(desk)
    lock = worker.lock_transaction

    async def message_before_the_lock(db):
        monkeypatch.setattr(worker, "lock_transaction", lock)
        await late_message(desk)
        await lock(db)

    monkeypatch.setattr(worker, "lock_transaction", message_before_the_lock)
    await desk.tick()
    assert notes(desk) == [NOT_CONFIRMED.format("the owner sent another message in between"), None]
    assert await owners(desk) == ("delivered", None) and await requests(desk) == [("open", None)]


async def test_yes_in_a_thread(desk):  # noqa: F811
    """In another thread it is text, and it stands before the next "yes". So the Supervisor asks again."""
    await reply(desk, "synthetic-key-0", "unprompted", at=ASKED - timedelta(minutes=1))
    await reply(desk)
    await say(desk, thread_id="part-1")
    await desk.tick()
    assert await owners(desk) == ("delivered", None)
    await say(desk, sent=NOW, now=NOW)
    await desk.tick()
    assert notes(desk) == [NOT_CONFIRMED.format("it was written in the thread of another message"),
                           NOT_CONFIRMED.format("the owner sent another message in between")]
    assert await requests(desk) == [("open", None)]
    reference = await reply(desk, "synthetic-key-2", at=NOW + timedelta(seconds=1))
    later = NOW + timedelta(seconds=30)
    desk.now = later
    await say(desk, sent=later, now=later, thread_id="part-5")
    await desk.tick()
    assert notes(desk)[2:] == [CONFIRMED.format(reference)]


async def test_not_written_opens_the_request_again(desk):  # noqa: F811
    """A prompt opens before the paste. When it is gone, the same "yes" confirms the same request."""
    reference = await reply(desk)
    await say(desk)
    desk.terminal.at_step(BEFORE_PASTE, PERMISSION)
    await desk.tick()
    assert (await owners(desk))[:2] == WAITS and texts(desk) == []
    assert await requests(desk) == [("open", None)]
    desk.terminal.show(IDLE)
    await desk.tick()
    assert notes(desk) == [CONFIRMED.format(reference)] and texts(desk)[0].endswith("\nThe owner's words:\nyes ")
    assert (await owners(desk))[:2] == ("delivered", None) and await requests(desk) == [("confirmed", None)]
    async with desk.sessions() as db:
        assert (await db.scalar(select(ConversationConfirmation))).confirmed_at == SENT


async def test_unclear_delivery_cancels_the_request(desk):  # noqa: F811
    """Nobody knows whether the Supervisor has read it. It must ask again."""
    await reply(desk)
    await say(desk)
    desk.terminal.at_step(("read", 6), "exited-120x40")
    desk.terminal.after_enter = "exited-120x40"
    await desk.tick()
    assert "Enter" in desk.terminal.steps and await owners(desk) == ("may_not_have_arrived", None, MAYBE)
    assert await requests(desk) == [("cancelled", "may_not_have_arrived")]


async def test_team_lost_cancels_the_request(desk):  # noqa: F811
    await reply(desk)
    await say(desk)

    async def lose_the_team():
        async with desk.sessions.begin() as db:
            await cancel_for(db, actor_id=ACTOR, reason="team_lost", now=NOW)

    desk.terminal.at[BEFORE_PASTE] = lose_the_team
    await desk.tick()
    assert texts(desk) == [] and (await owners(desk))[:2] == ("failed", "team_lost")
    assert await requests(desk) == [("cancelled", "team_lost")]


async def test_same_action_again_with_a_new_key_is_a_new_request(desk):  # noqa: F811
    """The "yes" confirms the request that is open, not the older one with the same words."""
    first = await reply(desk)
    second = await reply(desk, "synthetic-key-2", at=ASKED + timedelta(minutes=1))
    await say(desk)
    await desk.tick()
    assert first != second and notes(desk) == [CONFIRMED.format(second)]
    assert await requests(desk) == [("cancelled", "newer_request"), ("confirmed", None)]


async def test_repeat_after_the_yes_keeps_the_confirmation(desk):  # noqa: F811
    """The Supervisor did not get the answer of its call and calls again with the same key."""
    reference = await reply(desk)
    await say(desk)
    await desk.tick()
    assert await reply(desk, at=NOW) == reference
    assert await requests(desk) == [("confirmed", None)]
