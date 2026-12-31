"""A message that was sent before its chat was linked never reaches the new Supervisor (v4.7, #3464)."""
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import delete, update

from app.models.database import (
    ConversationConfirmation, ConversationImage, ConversationLink, ConversationLinkCode, ConversationMessage,
    MailExternalActor, TeamDirector,
)
from app.services.conversation import channels, links
from app.services.conversation.confirmations import evaluate
from tests.conversation.conftest import ACTOR, NOW, link
from tests.conversation.test_confirmations import ask
from tests.conversation.test_intake import MINUTE, SECOND, WORDS, edit, message, take, told
from tests.conversation.test_intake_images import picture
from tests.conversation.test_links import OTHER_ACTOR, change, new_code, rows
from tests.conversation.test_links import factory as factory

pytestmark = pytest.mark.asyncio

BEFORE = "This message wa"
LINKED = "This chat is li"
LATE = {
    "text": message(1, sent_at=NOW - SECOND), "yes": message(1, "yes", sent_at=NOW - SECOND),
    "image": picture(1, sent_at=NOW - SECOND), "only an image": picture(1, "", sent_at=NOW - SECOND),
    "too long": message(1, "x" * 4_001, sent_at=NOW - SECOND)}


@pytest.fixture(params=[0, -10, 10], ids=["right clock", "slow clock", "fast clock"])
def clock(request):
    """The controller's time at the moment of the code. The channel's time of the code is always ``NOW``."""
    return NOW + request.param * MINUTE


async def link_again(sessions, clock=NOW, actor_id=OTHER_ACTOR):
    """The chat was linked to ``ACTOR``. Its owner sends a new code, for this Supervisor or for another one."""
    async with sessions.begin() as db:
        db.add(link(101, chat_key="D1", linked_at=NOW - 60 * MINUTE))
        await db.flush()
        await db.execute(update(MailExternalActor).where(MailExternalActor.id == OTHER_ACTOR).values(owner_user_id=1))
        db.add(TeamDirector(preset_id=2, user_id=1))
        await links.remove_link(db, 101, reason="user_removed", now=clock, recording_actor={"actor_kind": "system"})
    code = await new_code(sessions, actor_id=actor_id, now=clock)
    assert await take(sessions, message(100, code), now=clock) == ["linked"]


async def owners(sessions):
    """Each message of the owner, without the code that made the link."""
    return [row for row in await rows(sessions, ConversationMessage)
            if row.direction == "in" and row.external_message_id != "1.100"]


@pytest.mark.parametrize("actor_id", [OTHER_ACTOR, ACTOR], ids=["another", "the same"])
@pytest.mark.parametrize("kind", [*LATE, "edited"])
async def test_a_message_from_before_the_code_is_refused(factory, clock, actor_id, kind):  # noqa: F811
    """Also when the channel sends it twice. Only the times of the channel count."""
    await link_again(factory, clock, actor_id)
    late, now = LATE.get(kind, LATE["text"]), clock + 5 * SECOND
    if kind == "edited":
        for _ in range(2):
            await edit(factory, replace(late, text="other words"), now=now)
    assert await take(factory, late, late, now=now) == ["repeated" if kind == "edited" else "stored", "repeated"]
    [row] = await owners(factory)
    assert (row.actor_id, row.state, row.state_reason, row.body) == (actor_id, "failed", "before_link", None)
    assert await rows(factory, ConversationImage) == [] and await told(factory) == [LINKED, BEFORE]
    [notice] = [message for message in await rows(factory, ConversationMessage)
                if message.kind == "notice" and message.in_reply_to_id == row.id]
    assert notice.body == (
        "Synth City: This message was sent before this chat was linked to its present Supervisor. "
        "Nothing was delivered. Send it again if it is for this Supervisor.")


async def test_a_message_from_after_the_code_is_taken(factory, clock):  # noqa: F811
    await link_again(factory, clock)
    after = NOW + timedelta(microseconds=1)
    events = message(1, sent_at=after), picture(2, sent_at=after), message(3, "yes", sent_at=after)
    assert await take(factory, *events, now=clock + 5 * SECOND) == ["stored"] * 3
    assert [(row.actor_id, row.state, row.body) for row in await owners(factory)] == [
        (OTHER_ACTOR, "waiting", words) for words in (WORDS, WORDS, "yes")]
    assert len(await rows(factory, ConversationImage)) == 1 and await told(factory) == [LINKED]


@pytest.mark.parametrize("kind", ["yes", "text", "image", "edited"])
async def test_it_does_not_touch_a_request(factory, monkeypatch, kind):  # noqa: F811
    """The next "yes" of the owner counts for the open request. One that has its "yes" stays confirmed."""
    monkeypatch.setattr(channels, "_connected_since", {"slack": lambda: NOW - MINUTE})
    await link_again(factory)
    async with factory.begin() as db:
        [new] = [row.id for row in await rows(factory, ConversationLink) if row.removed_at is None]
        request = await ask(db, new, sent=(30,), now=NOW)

    async def arrives(number):
        late = replace(LATE.get(kind, LATE["text"]), external_message_id=f"2.{number}")
        await (edit(factory, late, now=NOW + 2 * MINUTE) if kind == "edited"
               else take(factory, late, now=NOW + 2 * MINUTE))

    await arrives(1)
    await take(factory, message(3, "yes", sent_at=NOW + 90 * SECOND), now=NOW + 2 * MINUTE)
    async with factory.begin() as db:
        [yes] = [row for row in await owners(factory) if row.external_message_id == "1.3"]
        assert (await evaluate(db, yes, now=NOW + 2 * MINUTE)).message_id == request.id
        # Everything of the new link in one second: whole seconds would put the late message in between.
        await db.execute(update(ConversationConfirmation).values(
            state="confirmed", answer_message_id=yes.id, fully_sent_at=NOW - timedelta(milliseconds=500)))
    await arrives(2)
    assert [row.state for row in await rows(factory, ConversationConfirmation)] == ["confirmed"]
    assert [row.state_reason for row in await owners(factory)] == ["before_link", None, "before_link"]


@pytest.mark.parametrize("gone", [False, True])
async def test_only_the_code_that_made_the_link_counts(factory, gone):  # noqa: F811
    """A later code in the chat links nothing. The row of the first one is deleted after 30 days."""
    await link_again(factory)
    if gone:
        await change(factory, delete(ConversationMessage).where(ConversationMessage.external_message_id == "1.100"))
    later = NOW + 5 * MINUTE
    await take(factory, message(2, await new_code(factory, now=later), sent_at=later), now=later)
    await take(factory, message(1, sent_at=later - SECOND), message(3, sent_at=NOW - 30 * MINUTE), now=later)
    assert [(row.kind, row.state, row.state_reason) for row in await owners(factory)] == [
        ("link_code", "failed", "link_code"), ("text", "waiting", None),
        ("text", "expired", None) if gone else ("text", "failed", "before_link")]


async def test_a_code_that_arrives_after_its_edit_is_cancelled(factory):  # noqa: F811
    await link_again(factory)
    original = message(1, await new_code(factory), sent_at=NOW - SECOND)
    await edit(factory, replace(original, text="other words"))
    assert await take(factory, original) == ["repeated"] and await told(factory) == [LINKED, BEFORE]
    assert (await rows(factory, ConversationLinkCode))[-1].cancelled_at == NOW


@pytest.mark.parametrize("how, age, notices", [
    ("deleted", SECOND, ["You deleted the"]), ("deleted", 20 * MINUTE, []), ("edited", 20 * MINUTE, [])])
async def test_what_a_deletion_and_an_old_edit_say_stays(factory, how, age, notices):  # noqa: F811
    await link_again(factory)
    await edit(factory, message(1, sent_at=NOW - age), how)
    assert await told(factory) == [LINKED, *notices] and [(row.state, row.body) for row in await owners(factory)] == [
        ("failed", None)]
