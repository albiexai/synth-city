"""Read Slack's events, and store what the owner did in the direct message with the app (v4.7, #2764).

What the owner did and we cannot read as text is never silent: it can be a "no" between a request and a "yes". The
socket has checked the workspace and the app of each event. Intake checks the chat and the sender.
"""
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.conversation import intake
from app.services.conversation.file_types import declared_kind
from app.services.conversation.intake import Change, InboundEvent
from app.services.conversation.slack.client import _time_of
from app.services.conversation.tasks import to_the_end

_MARK = re.compile(r"<([^<>]+)>")
_FILE_ID = re.compile(r"[A-Z0-9]{1,40}")
_ADDED_BY_SLACK = ("", "http://", "https://", "mailto:", "tel:")


def _shown(mark: re.Match) -> str:
    """A mention or a link as the owner sees it. A link with a text of its own also shows its address."""
    target, _, label = mark[1].partition("|")
    if target[:1] in ("@", "#"):
        return target[0] + (label.lstrip("@#") or target[1:])
    if target[:1] == "!":  # a group, everyone here, or a date
        return label or "@" + target[1:].rpartition("^")[2]
    if not label or target in [start + label for start in _ADDED_BY_SLACK]:
        return label or target
    return f"{label} ({target})"


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    # Slack's own marks have plain brackets. The owner's are escaped. "&amp;" is last, or it would make new ones.
    return _MARK.sub(_shown, value).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _dicts(value: object) -> list[dict]:
    return [_dict(entry) for entry in value] if isinstance(value, list) else []


def _is_voice(file: dict) -> bool:
    return file.get("subtype") == "slack_audio" or str(file.get("mimetype")).startswith("audio/")


def _content(message: dict) -> tuple[str, tuple[str, ...]]:
    """The kind of the message, and Slack's ids of all its files in order. No ids when one file is not taken.

    A list that cannot be read is never "text": its words could be a "yes".
    """
    files, subtype = message.get("files", []), message.get("subtype")
    if files == []:
        return "text" if subtype is None else "other", ()
    if not isinstance(files, list) or subtype not in (None, "file_share"):
        return "other", ()
    ids = []
    for file in map(_dict, files):
        file_id = file.get("id")
        # The loader looks at the bytes, too.
        if declared_kind(file.get("mimetype")) and isinstance(file_id, str) and _FILE_ID.fullmatch(file_id):
            ids.append(file_id)
    if len(ids) == len(files):
        return "file", tuple(ids)
    return "voice" if all(map(_is_voice, map(_dict, files))) else "other", ()


def _removed(file: dict) -> bool:
    """A file that the owner removed stays in the list as a "tombstone"."""
    return file.get("mode") == "tombstone"


def _files_left(message: dict) -> list:
    return [file.get("id") for file in _dicts(message.get("files")) if not _removed(file)]


def _by_a_person_of(team_id: str, message: dict) -> bool:
    return not message.get("bot_id") and message.get("user_team") in (None, team_id)


def _event(payload: dict, chat: object, sender: object, time: object, *, message_id: str | None = None,
           kind: str = "text", text: object = None, forwarded: bool = False, edited: bool = False,
           thread_id: str | None = None, images: tuple[str, ...] = ()) -> InboundEvent:
    sent_at = _time_of(time)
    if sent_at is None or not isinstance(chat, str) or not isinstance(sender, str):
        # The socket does not acknowledge it, and a "yes" after this gap does not count.
        raise ValueError("slack_event_unreadable")
    return InboundEvent(
        channel="slack", account_key=f"{payload['team_id']}:{payload['api_app_id']}", chat_key=chat, sender_key=sender,
        sender_alt_key=None, external_message_id=message_id or time, sent_at=sent_at, content_kind=kind,
        entry_method="typed", text=_text(text), forwarded=forwarded, edited=edited, thread_id=thread_id,
        images=images)


def _read_change(payload: dict, event: dict) -> tuple[InboundEvent, Change] | None:
    """An edit or a deletion, with the id and the time of the original. It can only cancel something."""
    old, new = _dict(event.get("previous_message")), _dict(event.get("message"))
    if not all(_by_a_person_of(payload["team_id"], message) for message in (old, new)):
        return None
    # A deleted message that has answers in a thread stays as a "tombstone".
    if event["subtype"] == "message_deleted" or new.get("subtype") == "tombstone":
        original = event.get("deleted_ts") or old.get("ts") or new.get("ts")
        # Without a sender, only a message that is stored can be cancelled.
        return _event(payload, event.get("channel"), old.get("user") or "", original), "deleted"
    # A removed file is in the old version, too, so only the new one counts. Without an old one, no lists are compared.
    same_files = not any(map(_removed, _dicts(new.get("files")))) and (not old or _files_left(old) == _files_left(new))
    if new and same_files and (not new.get("edited") or new.get("text") == old.get("text")):
        return None  # Slack added a preview, for example
    return _event(payload, event.get("channel"), new.get("user") or "", new.get("ts"), text=new.get("text")), "edited"


def read(payload: dict) -> tuple[InboundEvent, Change | None] | None:
    """What a person did in a direct message, or None. ``ValueError`` when it cannot be read."""
    event = _dict(payload.get("event"))
    user, chat, subtype = event.get("user"), event.get("channel"), event.get("subtype")
    if event.get("type") == "reaction_added":
        item, time = _dict(event.get("item")), event.get("event_ts")
        if item.get("type") != "message" or not user:
            return None
        # It can be in a channel. Only a direct message has a link, so intake ignores the others.
        return _event(payload, item.get("channel"), user, time, message_id=f"reaction:{time}", kind="other"), None
    if event.get("type") != "message":
        return None
    chat_type = event.get("channel_type")  # Slack's documents do not promise it
    if chat_type not in (None, "im"):
        return None
    if subtype in ("message_changed", "message_deleted"):
        return _read_change(payload, event)
    if not user or not _by_a_person_of(payload["team_id"], event):
        return None
    sent, time = event.get("ts"), event.get("event_ts")
    # A subtype that we do not know can be about an older message. Then the id of that one would make it a repeat.
    about_another = subtype not in (None, "file_share") and time not in (None, sent)
    forwarded = any(each.get("is_share") or each.get("is_msg_unfurl") for each in _dicts(event.get("attachments")))
    thread = event.get("thread_ts")  # the first message of a thread names itself
    if thread in (None, sent):
        thread_id = None
    else:  # no message has the empty id, so a "yes" in a thread that we cannot read never counts
        thread_id = thread if isinstance(thread, str) else ""
    # Without a type it can come from a group. So it is not silent, but it cannot link that chat or be a "yes".
    kind, files = _content(event) if chat_type else ("other", ())
    return _event(
        payload, chat, user, time if about_another else sent, message_id=f"other:{time}" if about_another else None,
        kind=kind, text=event.get("text"), forwarded=forwarded, edited=bool(event.get("edited")), thread_id=thread_id,
        images=files), None


async def store(
    sessions: async_sessionmaker[AsyncSession], payload: dict, *, clock: Callable[[], datetime],
    sent_again: bool = False,
) -> None:
    """Store the event and commit. When it raises, nothing is stored, and Slack must send it again."""
    found = read(payload)
    if found is None:
        return
    event, change = found

    async def write() -> None:
        async with sessions() as db:
            if change:
                await intake.changed(db, event, change=change, now=clock())
            else:
                await intake.receive(db, replace(event, sent_again=sent_again), now=clock())

    await to_the_end(write())
