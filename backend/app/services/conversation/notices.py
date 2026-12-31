"""Fixed texts of the factory that tell the owner what happens to their message. They never quote it."""
import re
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import ConversationLink, ConversationMessage
from app.services.conversation import limits
from app.services.conversation.outbound import enqueue, lock_transaction
from app.services.supervisor_sessions.chat_screen import MIN_WIDTH

# For a message that the Supervisor has. ``prompt_watch`` finds it again by this text.
PERMISSION_NOTICE = "Synth City: Your Supervisor asks for a permission in its terminal. Open it to answer."
_WAITS = " Your message waits until {time}."
_ADMIN_STOP = "An admin stopped your Supervisor. The Supervisor page shows who."
_CANCELLED = "You {did} the message before it was delivered, so it was cancelled."


def _minutes(limit) -> int:
    return int(limit.total_seconds() // 60)


# A text with {time} is a waiting notice.
_TEXTS = {
    "prompt": "Your Supervisor is waiting at a prompt. Open its terminal to answer." + _WAITS,
    "unsent_text": "There is unsent text in your Supervisor's terminal. Send or clear it there." + _WAITS,
    "typing": "Someone is typing in the terminal." + _WAITS,
    "ended": "Your Supervisor is stopped. Start it in the web app, the Android app or the terminal client." + _WAITS,
    "narrow_terminal": (
        f"Your Supervisor's terminal is too narrow for chat. It has {{detail}} columns and needs {MIN_WIDTH}. "
        "Make it wider." + _WAITS),
    "no_bracketed_paste": (
        "Your Supervisor's terminal cannot take a chat message now. Chat needs tmux 3.7 or newer, and this terminal "
        "runs in {detail}." + _WAITS),
    "other_wait": "Your Supervisor cannot read messages right now." + _WAITS,
    "no_team": "This chat's Supervisor no longer serves a team. Link this chat again on the Supervisor page.",
    "team_lost": "Your Supervisor lost a team, so your waiting message was cancelled.",
    "outside": "Your Supervisor runs outside the factory, so chat cannot reach it.",
    "not_connected": (
        "The factory was not connected. Your message was not carried out. Send it again if you still need it."),
    "expired": (
        f"Your message was not delivered in {_minutes(limits.MESSAGE_EXPIRY)} minutes. "
        "Send it again if you still need it."),
    "may_not_have_arrived": (
        "Your message may not have arrived, and its text may still be in the terminal's input line. "
        "Check there before you send it again."),
    "text_left_in_line": (
        "Your message was not sent to your Supervisor. Its text is still in the terminal's input line. "
        "Send or clear it there."),
    "start_fresh": (
        "This Supervisor was started before chat was available, or continues an old conversation. "
        "Start it fresh in the web app, then send your message again."),
    "code_not_sent": (
        "That was a link code. It was not sent to your Supervisor. Make a new code if you still need one."),
    "confirmation_expired": (
        f"You said yes, but your Supervisor did not act on it in {_minutes(limits.CLAIM_DEADLINE)} minutes. "
        "The confirmation has ended. It must ask you again."),
    "confirmation_restarted": (
        "The factory restarted, so your yes no longer counts. Your Supervisor may have acted on it before. "
        "If it still needs your yes, it asks you again."),
    "edited": _CANCELLED.format(did="changed"),
    "deleted": _CANCELLED.format(did="deleted"),
    "before_link": (
        "This message was sent before this chat was linked to its present Supervisor. Nothing was delivered. "
        "Send it again if it is for this Supervisor."),
    "not_text": (
        "Only typed text, images (PNG, JPEG, GIF or WebP), PDF and plain text files work in this version. "
        "A text file with colours or control characters does not count as plain text. Nothing was delivered."),
    "forwarded": "Forwarded messages are not delivered. Send the message as new text instead.",
    "files_unavailable": (
        "This factory cannot take files, because its database has no fixed place. Nothing was delivered. "
        "Text works as before."),
    "too_many_files": (
        f"Your message has more than {limits.IMAGES_PER_MESSAGE} files, so nothing of it was delivered. "
        "Send it again with fewer."),
    "too_many_files_today": (
        f"Your Supervisor and you can send {limits.IMAGES_PER_SUPERVISOR_PER_DAY} files in 24 hours together, "
        "so your message was not delivered. Send it without files, or later."),
    "file_not_loaded": (
        "A file of your message could not be loaded, so nothing of the message was delivered. Send it again."),
    "file_too_large": (
        "A file of your message is too large, so nothing of the message was delivered. "
        "Send it again with a smaller one."),
    "file_wrong_type": "This file is not what its type says.",
    "file_not_utf8": "This text file is not in UTF-8. Save it as UTF-8 and send it again.",
    "file_unsafe_characters": "This text file has control or hidden characters, so it was not delivered.",
    "file_permission_missing": (
        "The Slack app may not read files, so your message was not delivered. Install the app again with the "
        "permission files:read. Text works as before."),
    "too_long": (
        f"Your message is longer than {limits.MESSAGE_MAX_CHARS:,} characters, so it was not delivered. "
        "Send a shorter one."),
    "queue_full": (
        f"{limits.WAITING_MESSAGES_PER_SUPERVISOR} messages already wait for your Supervisor, so this one was not "
        "delivered. Send it again later."),
    "rate": (
        f"This chat takes {limits.MESSAGES_PER_LINK_PER_MINUTE} messages a minute and "
        f"{limits.MESSAGES_PER_LINK_PER_HOUR} an hour, so this one was not delivered. Send it again later."),
    "harness_unsupported": "This Supervisor's harness does not support chat yet.",
    "reply_file_not_sent": "A file of this answer could not be sent.",
    "reply_file_permission_missing": (
        "A file of this answer could not be sent, because the Slack app may not send files. "
        "Install the app again with the permission files:write. Text works as before."),
    "reply_file_unclear": (
        "A file of this answer may not have arrived. Any files after it were not sent."),
}
# What a detail may look like, and the words when it does not.
_DETAILS = {
    "narrow_terminal": (re.compile(r"[0-9]{1,4}"), "too few"),
    "no_bracketed_paste": (re.compile(r"tmux [0-9A-Za-z.-]{1,20}"), "an unknown version of tmux"),
}


def _text(reason: str, expires_at: datetime | None, detail: str | None, *, channel: str) -> str:
    form, words = _DETAILS.get(reason, (None, ""))
    if form and detail and form.fullmatch(detail):
        words = detail
    deadline = ""
    if expires_at is not None:
        utc = expires_at.replace(tzinfo=UTC) if expires_at.tzinfo is None else expires_at.astimezone(UTC)
        deadline = f"{utc:%H:%M} UTC"
        if channel == "slack":
            deadline = f"<!date^{int(utc.timestamp())}^{{time}}|{deadline}>"
    return "Synth City: " + _TEXTS[reason].format(time=deadline, detail=words)


def missed_notice(count: int, first: datetime, last: datetime, *, at_least: bool) -> str:
    """For Slack: how many messages never arrived, and from when. Nothing of them, and they are not delivered."""
    def moment(at: datetime) -> str:
        utc = at.replace(tzinfo=UTC)
        return f"<!date^{int(utc.timestamp())}^{{date_short}} {{time}}|{utc:%Y-%m-%d %H:%M} UTC>"

    if count == 1 and not at_least:
        told, it = f"1 message from you did not arrive, sent {moment(first)}", "it"
    else:
        told = f"{'At least ' if at_least else ''}{count} messages from you did not arrive, sent from " \
               f"{moment(first)} to {moment(last)}"
        it = "them"
    return f"Synth City: {told}. The factory does not deliver {it} later. Send {it} again if you still need {it}."


async def tell_admin_stop(db: AsyncSession, actor_id: int, *, now: datetime) -> None:
    """Tell the owner in the chat that they chose for messages without a question. The caller commits.

    The Supervisor may serve no team any more, so the link's delivery rules do not count here.
    """
    await lock_transaction(db)
    link = await db.scalar(select(ConversationLink).where(
        ConversationLink.actor_id == actor_id, ConversationLink.receives_unprompted,
        ConversationLink.removed_at.is_(None)))
    if link is not None:
        await enqueue(db, link, kind="notice", body="Synth City: " + _ADMIN_STOP, now=now)


async def notify(
    db: AsyncSession, message: ConversationMessage, reason: str, *, now: datetime, detail: str | None = None,
    link: ConversationLink | None = None,
) -> None:
    """Tell the owner once for each reason, in the caller's transaction. Every ``prompt_*`` is one reason.

    A waiting notice goes only to a message that still waits, after 15 seconds, and at most three times.
    The notice is sent on the message's own link, or on ``link``.
    """
    if reason.startswith("prompt_"):
        reason = "prompt"
    if reason not in _TEXTS:
        raise ValueError("conversation_notice_unknown")
    waiting = "{time}" in _TEXTS[reason]
    table = ConversationMessage
    await lock_transaction(db)
    with db.no_autoflush:
        # The object of the caller can be older than the lock.
        stored = (await db.execute(select(
            table.state, table.notified_reasons, table.waiting_notices, table.created_at, table.expires_at,
        ).where(table.id == message.id))).one()
        if reason in stored.notified_reasons:
            return
        if waiting and (stored.state != "waiting" or stored.waiting_notices >= limits.WAITING_NOTICES_PER_MESSAGE
                        or now < stored.created_at + limits.WAITING_NOTICE_DELAY):
            return
        link = link or await db.get_one(ConversationLink, message.link_id)
        await enqueue(db, link, kind="notice", body=_text(reason, stored.expires_at, detail, channel=link.channel),
                      in_reply_to=message, now=now)
        await db.execute(update(table).where(table.id == message.id).values(
            notified_reasons=[*stored.notified_reasons, reason], waiting_notices=stored.waiting_notices + waiting))
