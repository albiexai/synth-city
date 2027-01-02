"""The last part of a confirmation request (#3538): a fixed notification, plain text, and a line that follows the state."""
import json
from dataclasses import replace
from datetime import timedelta, timezone

import pytest
from sqlalchemy import select, update

from app.models.database import ConversationConfirmation, ConversationLink, ConversationPart
from app.services.conversation import limits, request_line
from app.services.conversation.channels import NotShown
from app.services.conversation.confirmations import create_request
from app.services.conversation.store import outbound_part
from tests.conversation.conftest import NOW
from tests.conversation.slack.conftest import FakeSlack
from tests.conversation.test_confirmations import ASK, arrive, at, say

pytestmark = pytest.mark.asyncio

ASKS = "The Supervisor asks for your decision. Open Slack to read it and to answer."
ACTION = "*delete* <!channel> :tada: <https://example.invalid|here>"
TARGET = "release <@U123> & <#C1> _now_"
CONFIRM, DECLINE = "synth_city_confirm", "synth_city_decline"


async def request(sessions, **columns):
    async with sessions.begin() as db:
        return await create_request(db, await db.get_one(ConversationLink, 1), **{**ASK, **columns}, now=NOW)


async def parts(sessions, message):
    async with sessions() as db:
        rows = (await db.scalars(select(ConversationPart).where(
            ConversationPart.message_id == message.id).order_by(ConversationPart.part_no))).all()
        return [await outbound_part(db, row) for row in rows]


async def test_the_request_has_one_part_more_than_its_text(sessions):
    message = await request(sessions)
    text, last = await parts(sessions, message)
    assert (text.text, text.parts_total, text.request) == ("The checks passed.", 1, None)  # no "(1/2)" mark
    # A channel without its own layout shows this text.
    assert last.text == 'Reply "yes" within 10 minutes to confirm: publish the release — v1.2.3 at abc1234'
    assert (last.request.reference, last.request.status) == (message.reference, "open")


@pytest.mark.parametrize("buttons", [False, True], ids=["without buttons", "with buttons"])
async def test_only_plain_text_ever_shows_the_action_and_target(sessions, monkeypatch, buttons):
    """Also after each change of the line. Formatting, links, mentions and emoji names stay as they are written."""
    monkeypatch.setattr(limits, "CONFIRMATION_BUTTONS_ON", buttons)
    *_, last = await parts(sessions, await request(sessions, action=ACTION, target=TARGET))
    async with FakeSlack().running() as fake:
        fake.answers |= {"chat.postMessage": {"ok": True, "ts": "1766577600.000200"}, "chat.update": {"ok": True}}
        client = fake.client()
        await client.post_request("D1", last.request, part_key="7:2")
        for status in ("received", "confirmed", "claimed", "closed"):
            changed = replace(last.request, status=status, at=NOW)
            assert await client.update_request("D1", "1766577600.000200", changed) is None
        forms = [form for _, _, form in fake.calls]
    assert json.loads(forms[0]["metadata"])["event_payload"] == {"part_key": "7:2"}  # the proof of a lost answer
    lines, offered = [], []
    for form in forms:
        assert form["text"] == ASKS  # the fallback text, which a phone shows
        shown, line, *actions = json.loads(form["blocks"])
        assert shown == {"type": "section", "text": {
            "type": "plain_text", "text": f"{ACTION} — {TARGET}", "emoji": False}}
        assert not any(word in json.dumps([line, actions]) for word in ("delete", "release"))
        lines.append(line["elements"][0]["text"])
        offered.append([button["action_id"] for block in actions for button in block["elements"]])
    when = f"<!date^{int(NOW.replace(tzinfo=timezone.utc).timestamp())}^{{time}}|12:00 UTC>"
    first = 'Or reply "yes" within 10 minutes.' if buttons else 'Reply "yes" within 10 minutes to confirm.'
    assert lines == [first, f"Received at {when}, waiting for your Supervisor",
                     f"Confirmed at {when}", f"Confirmed at {when}", "No longer open"]
    assert offered == ([[CONFIRM, DECLINE], [DECLINE], [DECLINE], [], []] if buttons else [[]] * 5)


class Shows:
    """A channel that can change the message of a request."""

    def __init__(self):
        self.seen, self.answer = [], None

    async def show_request(self, link, external_message_id, request):
        self.seen.append((external_message_id, request.status, request.at))
        return self.answer


async def delivered(sessions):
    """A request that has arrived, and what brings its line to the stored state."""
    message = await request(sessions)
    async with sessions.begin() as db:
        await arrive(db, message, 10, 11)
    channel, now = Shows(), [NOW]
    return channel, now, request_line.RequestLines(sessions, {"slack": channel}, clock=lambda: now[0])


async def change(sessions, **values):
    async with sessions.begin() as db:
        await db.execute(update(ConversationConfirmation).values(**values))


async def test_the_line_follows_the_stored_state(sessions):
    channel, now, lines = await delivered(sessions)
    await lines.refresh()
    assert channel.seen == []  # the message shows that already
    async with sessions.begin() as db:
        yes = await say(db, 60)
    for values in ({"state": "reserved", "answer_message_id": yes.id},
                   {"state": "confirmed", "confirmed_at": at(60)}, {"state": "claimed"}, {"state": "cancelled"}):
        await change(sessions, **values)
        await lines.refresh()
        await lines.refresh()  # no second call for the same line
    assert [(status, when) for _, status, when in channel.seen] == [
        ("received", at(60)), ("confirmed", at(60)), ("claimed", at(60)), ("closed", None)]
    assert {shown for shown, _, _ in channel.seen} == {"part-2"}
    # Only a link that is still there, and a request of the last day.
    await change(sessions, state="confirmed")
    now[0] = NOW + timedelta(days=1, seconds=1)
    await lines.refresh()
    now[0] = NOW
    async with sessions.begin() as db:
        await db.execute(update(ConversationLink).values(removed_at=NOW))
    await lines.refresh()
    assert len(channel.seen) == 4


@pytest.mark.parametrize("answer, tries", [
    (NotShown("synthetic_code", True), limits.REQUEST_LINE_TRIES), (NotShown("synthetic_code"), 1),
    (NotShown("ratelimited", True, 30), limits.REQUEST_LINE_TRIES),
], ids=["again", "never", "after a time"])
async def test_failed_change_of_the_line_changes_no_state(sessions, answer, tries):
    channel, now, lines = await delivered(sessions)
    await change(sessions, state="cancelled", cancel_reason="newer_request")
    channel.answer = NotShown("account_not_proved", True)  # not a try: nothing was asked of the chat
    for _ in range(5):
        await lines.refresh()
    channel.answer = answer
    for _ in range(6):
        await lines.refresh()
        await lines.refresh()  # Slack asked to wait
        now[0] += timedelta(seconds=answer.after_seconds or 0)
    assert len(channel.seen) == 5 + tries
    async with sessions() as db:
        stored = await db.scalar(select(ConversationConfirmation))
    assert (stored.state, stored.cancel_reason) == ("cancelled", "newer_request")
