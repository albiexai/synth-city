"""The calls to Slack's Web API that the chat needs.

An error carries a fixed code: no token, no address and no text of an answer.
"""
import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import BinaryIO, TypeVar
from urllib.parse import urlsplit

import httpx

from app.config import settings
from app.services.conversation import limits
from app.services.conversation.channels import NotShown, Prepared, Refused, Retry, Sent, Unclear
from app.services.conversation.file_types import FileKind, declared_kind
from app.services.conversation.store import RequestView

# These libraries write addresses and headers to the log at lower levels.
for _library in ("httpx", "httpcore"):
    logging.getLogger(_library).setLevel(logging.WARNING)

CALL_LIMIT = timedelta(seconds=15)
FIND_LIMIT = timedelta(seconds=30)
DOWNLOAD_LIMIT = timedelta(seconds=60)  # all waits for the network together
FILE_PIECE = 64 * 1024
UPLOAD_LIMIT = timedelta(seconds=40)  # for the bytes
SHARE_LIMIT = timedelta(seconds=40)  # Slack answers after it has processed and scanned the file
SEEN_LIMIT = timedelta(seconds=10)  # for the whole search. A share was not shown after 0.3 seconds, but after 0.9.
SEEN_PAUSE = timedelta(seconds=1)
HISTORY_PAGES = 5
HISTORY_PAGE = 100  # messages
# The subtypes of a message that a person writes. Each one has the id of its own time.
_WRITTEN = (None, "file_share", "thread_broadcast", "me_message")
PART_EVENT = "synth_city_part"
# A phone shows this text in its notification, and changes it there. So it never has the action or the target (#3524).
_ASKS = "The Supervisor asks for your decision. Open Slack to read it and to answer."
_BUTTONS = {"synth_city_confirm": "Confirm", "synth_city_decline": "Do not do it"}
_OFFERED = {"open": tuple(_BUTTONS), "received": ("synth_city_decline",), "confirmed": ("synth_city_decline",)}
TOKEN_REFUSED = frozenset({"invalid_auth", "account_inactive", "token_revoked", "not_allowed_token_type"})
_NOT_ACCEPTED = frozenset({"no_connection", "ratelimited", "rate_limited"})  # Slack has two names for it
# At an internal or fatal error, a part of the work can be done. An unavailable service does not say what it did.
_UNCLEAR = frozenset({
    "no_clear_answer", "internal_error", "fatal_error", "file_update_failed", "service_unavailable"})
_KNOWN = TOKEN_REFUSED | _NOT_ACCEPTED | _UNCLEAR | {
    "access_denied", "already_reacted", "channel_not_found", "file_deleted", "file_not_found", "is_archived",
    "message_not_found", "missing_scope", "msg_too_long", "no_permission", "no_reaction", "not_authed",
    "not_in_channel", "restricted_action", "team_added_to_org", "token_expired", "too_many_reactions",
}
_FILES = "https://files.slack.com/"  # With the slash, nothing can follow the name of the host.
_FILE_ID = re.compile(r"[A-Z0-9]{1,40}")
# Only the factory's exact date syntax can be restored after escaping a notice.
_NOTICE_DATE = re.compile(
    r"&lt;(!date\^-?[0-9]{1,14}\^(?:\{date_short\} )?\{time\}\|"
    r"(?:[0-9]{4}-[0-9]{2}-[0-9]{2} )?(?:[01][0-9]|2[0-3]):[0-5][0-9] UTC)&gt;")
_T = TypeVar("_T")


class SlackError(Exception):
    def __init__(self, code: str, after_seconds: float | None = None):
        super().__init__(code)
        self.code, self.after_seconds = code, after_seconds


@dataclass(frozen=True)
class SlackIdentity:
    """Who the bot token is. Slack does not name the app here."""

    team_id: str
    bot_user_id: str
    bot_id: str


@dataclass(frozen=True)
class SlackFile:
    """A file that ``file_info`` has checked."""

    id: str
    size: int
    kind: FileKind  # as Slack says. The bytes must agree.
    address: str = field(repr=False)


@dataclass(frozen=True)
class Listed:
    """A message of a chat's history, without its content."""

    ts: str
    sent_at: datetime
    sender: str | None  # the person of this workspace who wrote it; None for anything else
    has_replies: bool


def _ts(at: datetime) -> str:
    seconds, rest = divmod(at - datetime(1970, 1, 1), timedelta(seconds=1))
    return f"{seconds}.{rest.microseconds:06}"


def _rate_limited(answer: httpx.Response) -> SlackError:
    seconds = answer.headers.get("Retry-After", "")
    return SlackError("ratelimited", float(seconds) if re.fullmatch(r"[0-9]{1,6}", seconds) else None)


def _line(request: RequestView, *, buttons: bool) -> str:
    """What is true now. Only the factory's own words, so Slack can show the time in the owner's zone."""
    at = request.at and request.at.replace(tzinfo=timezone.utc)
    time = at and f"<!date^{int(at.timestamp())}^{{time}}|{at:%H:%M} UTC>"
    if request.status == "open":
        minutes = limits.CONFIRMATION_MAX_AGE // timedelta(minutes=1)
        if buttons:
            return f'Or reply "yes" within {minutes} minutes.'
        return f'Reply "yes" within {minutes} minutes to confirm.'
    if request.status == "received":
        return f"Received at {time}, waiting for your Supervisor"
    return "No longer open" if request.status == "closed" else f"Confirmed at {time}"


def _request_message(request: RequestView) -> dict[str, str]:
    """The fields of the last message of a request, as it is posted and as it is changed."""
    buttons = limits.CONFIRMATION_BUTTONS_ON
    blocks = [
        # ``plain_text`` without emoji names: no formatting, link or mention changes how these words look.
        {"type": "section", "text": {
            "type": "plain_text", "text": f"{request.action} — {request.target}", "emoji": False}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": _line(request, buttons=buttons)}]},
    ]
    if offered := _OFFERED.get(request.status, ()) if buttons else ():
        blocks.append({"type": "actions", "elements": [
            {"type": "button", "action_id": action, "value": request.reference,
             "text": {"type": "plain_text", "text": _BUTTONS[action]}} for action in offered]})
    return {"text": _ASKS, "blocks": json.dumps(blocks)}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _time_of(ts: object) -> datetime | None:
    """The time in a message id, in UTC. Its microseconds keep the order, so it is never a float."""
    if not isinstance(ts, str) or not re.fullmatch(r"[0-9]{1,10}\.[0-9]{6}", ts):
        return None
    seconds, micros = ts.split(".")
    return datetime(1970, 1, 1) + timedelta(seconds=int(seconds), microseconds=int(micros))


def _meaning(error: SlackError) -> Retry | Unclear | Refused:
    """What a failed call means when it shows something to the owner."""
    if error.code in _NOT_ACCEPTED:
        return Retry(error.after_seconds)
    return Unclear() if error.code in _UNCLEAR else Refused(error.code)


def _is_shared(file: object, file_id: str, channel: str) -> bool:
    """Whether Slack shows this file in this private chat: a share with the id of its message. ``ims`` is no proof."""
    shares = file.get("shares") if isinstance(file, dict) and file.get("id") == file_id else None
    private = shares.get("private") if isinstance(shares, dict) else None
    places = private.get(channel) if isinstance(private, dict) else None
    return isinstance(places, list) and any(isinstance(place, dict) and _time_of(place.get("ts")) for place in places)


def _is_slack_address(address: object) -> bool:
    try:
        parts = urlsplit(address) if isinstance(address, str) else None
        return parts is not None and parts.scheme == "wss" and bool(
            re.fullmatch(r"([a-z0-9-]+\.)*slack\.com", parts.hostname or ""))
    except ValueError:
        return False


class SlackClient:
    def __init__(self, bot_token: str, app_token: str, *, api_url: str = "https://slack.com/api",
                 file_transport: httpx.AsyncBaseTransport | None = None):
        """``file_transport`` is for tests. Without it, files come over the network."""
        self._bot_token, self._app_token, self._api_url = bot_token, app_token, api_url
        self._file_transport = file_transport
        self._identity: SlackIdentity | None = None

    async def _call(self, method: str, token: str, wait: timedelta | None = None, **fields: str) -> dict:
        try:
            limit = (CALL_LIMIT if wait is None else wait).total_seconds()
            waits = httpx.Timeout(limit, connect=5)
            async with asyncio.timeout(limit), httpx.AsyncClient(follow_redirects=False, timeout=waits) as http:
                answer = await http.post(
                    f"{self._api_url}/{method}", data=fields, headers={"Authorization": f"Bearer {token}"})
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise SlackError("no_connection") from None
        except (httpx.HTTPError, TimeoutError):
            raise SlackError("no_clear_answer") from None
        if answer.status_code == 429:
            raise _rate_limited(answer)
        try:
            body = answer.json()
        except ValueError:
            body = None
        ok = body.get("ok") if isinstance(body, dict) else None
        if answer.status_code != 200 or not isinstance(ok, bool):  # Slack may have done it
            raise SlackError("no_clear_answer")
        if not ok:
            code = body.get("error")
            raise SlackError(code if isinstance(code, str) and code in _KNOWN else "slack_error")
        return body

    async def auth_test(self) -> SlackIdentity:
        body = await self._call("auth.test", self._bot_token)
        if not body.get("bot_id"):  # the token of a person
            raise SlackError("not_allowed_token_type")
        found = [body.get(name) for name in ("team_id", "user_id", "bot_id")]
        if not all(isinstance(value, str) and value for value in found):
            raise SlackError("no_clear_answer")
        self._identity = SlackIdentity(*found)
        return self._identity

    async def open_connection(self) -> str:
        """An address for one connection. It is a secret: never log it."""
        address = (await self._call("apps.connections.open", self._app_token)).get("url")
        if not _is_slack_address(address):
            raise SlackError("foreign_socket_address")
        return address

    async def post_message(self, channel: str, text: str, *, part_key: str,
                           notice: bool = False) -> Sent | Retry | Unclear | Refused:
        """Allow a localized date in a factory notice. Ordinary chat text stays literal."""
        plain = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        dates = 0
        if notice:
            plain, dates = _NOTICE_DATE.subn(r"<\1>", plain)
        return await self._post(channel, part_key, text=plain, mrkdwn="true" if dates else "false")

    async def post_request(self, channel: str, request: RequestView, *, part_key: str) -> Sent | Retry | Unclear | Refused:
        return await self._post(channel, part_key, **_request_message(request))

    async def update_request(self, channel: str, ts: str, request: RequestView) -> NotShown | None:
        try:
            await self._call("chat.update", self._bot_token, channel=channel, ts=ts, **_request_message(request))
        except SlackError as error:
            return NotShown(error.code, error.code in _NOT_ACCEPTED | _UNCLEAR, error.after_seconds)
        return None

    async def _post(self, channel: str, part_key: str, **fields: str) -> Sent | Retry | Unclear | Refused:
        metadata = {"event_type": PART_EVENT, "event_payload": {"part_key": part_key}}
        try:
            body = await self._call(
                "chat.postMessage", self._bot_token, channel=channel, metadata=json.dumps(metadata),
                unfurl_links="false", unfurl_media="false", **fields)
        except SlackError as error:
            return _meaning(error)
        sent_at = _time_of(body.get("ts"))
        return Sent(body["ts"], sent_at) if sent_at else Unclear()

    async def react(self, channel: str, ts: str, *, on: bool) -> NotShown | None:
        """Put our eyes on this message, or take them away. None also when that was done before."""
        method, done = ("reactions.add", "already_reacted") if on else ("reactions.remove", "no_reaction")
        try:
            await self._call(method, self._bot_token, channel=channel, timestamp=ts, name="eyes")
        except SlackError as error:
            if error.code != done:
                return NotShown(error.code, error.code in _NOT_ACCEPTED | _UNCLEAR, error.after_seconds)
        return None

    async def can_read(self, channel: str) -> bool | Retry:
        """Whether the bot is in this chat: Slack lets it read no other one. What it read is not used.

        ``Retry``: Slack did not say.
        """
        try:
            await self._call("conversations.history", self._bot_token, channel=channel, limit="1")
        except SlackError as error:
            return Retry(error.after_seconds) if error.code in _NOT_ACCEPTED | _UNCLEAR else False
        return True

    async def find_part(self, channel: str, part_key: str, *, since: datetime) -> Sent | None:
        """The part, if Slack has it from our own bot. None also when Slack does not tell."""
        oldest = since.replace(tzinfo=timezone.utc).timestamp()
        fields = {"channel": channel, "include_all_metadata": "true", "limit": "100", "oldest": f"{oldest:.6f}"}
        try:
            async with asyncio.timeout(FIND_LIMIT.total_seconds()):
                ours = (self._identity or await self.auth_test()).bot_id
                for _ in range(HISTORY_PAGES):
                    body = await self._call("conversations.history", self._bot_token, **fields)
                    for message in body.get("messages") or ():
                        # Anyone in the workspace can copy the metadata, but not the bot id.
                        if message.get("bot_id") != ours:
                            continue
                        metadata = message.get("metadata") or {}
                        key = (metadata.get("event_payload") or {}).get("part_key")
                        sent_at = _time_of(message.get("ts"))
                        if metadata.get("event_type") == PART_EVENT and key == part_key and sent_at:
                            return Sent(message["ts"], sent_at)
                    cursor = (body.get("response_metadata") or {}).get("next_cursor")
                    if not cursor:
                        return None
                    fields["cursor"] = cursor
        except (SlackError, TimeoutError):
            pass
        return None

    async def history(
        self, channel: str, *, oldest: datetime, latest: datetime, cursor: str = "", thread: str | None = None,
    ) -> tuple[list[Listed], str]:
        """One page of the chat, or of one thread, and the cursor of the next page. ``SlackError`` when not read."""
        fields = {"channel": channel, "limit": str(HISTORY_PAGE), "oldest": _ts(oldest), "latest": _ts(latest)}
        if thread:
            fields["ts"] = thread
        if cursor:
            fields["cursor"] = cursor
        team = (self._identity or await self.auth_test()).team_id
        body = await self._call(
            "conversations.replies" if thread else "conversations.history", self._bot_token, **fields)
        messages, more = body.get("messages"), body.get("response_metadata")
        if not isinstance(messages, list):
            raise SlackError("no_clear_answer")
        listed = []
        for message in messages:
            sent_at = _time_of(message.get("ts")) if isinstance(message, dict) else None
            if sent_at is None:
                continue
            user, replies = message.get("user"), message.get("reply_count")
            person = (not message.get("bot_id") and message.get("subtype") in _WRITTEN
                      and message.get("user_team") in (None, team) and isinstance(user, str))
            listed.append(Listed(message["ts"], sent_at, user if person else None,
                                 type(replies) is int and replies > 0))
        cursor = more.get("next_cursor") if isinstance(more, dict) else None
        return listed, cursor if isinstance(cursor, str) else ""

    async def file_info(self, file_id: str, *, owner: str) -> SlackFile:
        """The file that this user put into the chat. ``SlackError`` when it may not or cannot be loaded."""
        file = (await self._call("files.info", self._bot_token, file=file_id)).get("file")
        if not isinstance(file, dict) or file.get("id") != file_id or not isinstance(file.get("mode"), str):
            raise SlackError("no_clear_answer")
        # Slack makes a snippet of a text. The others: a link to another place, or the rest of a removed file.
        if file["mode"] not in ("hosted", "snippet"):
            raise SlackError("file_not_at_slack")
        user, size, address, mime_type = (file.get(name) for name in ("user", "size", "url_private", "mimetype"))
        if not isinstance(user, str) or type(size) is not int or size < 0 or not isinstance(mime_type, str):
            raise SlackError("no_clear_answer")
        if user != owner:
            raise SlackError("file_of_another_user")
        if (kind := declared_kind(mime_type)) is None:
            raise SlackError("file_wrong_type")
        if not size:
            raise SlackError("file_empty")
        if size > settings.bridge_attachment_max_bytes:
            raise SlackError("file_too_large")
        if not isinstance(address, str) or not address.startswith(_FILES):
            raise SlackError("foreign_file_address")
        return SlackFile(file_id, size, kind, address)

    @asynccontextmanager
    async def download(self, file: SlackFile) -> AsyncIterator[AsyncIterator[bytes]]:
        """The bytes of the file as they arrive, for ``write_image``. ``SlackError`` when they are not all there.

        The time of the caller does not count, and the limit never stops the caller. Of the types, only a web page is
        refused here: Slack can send one to sign in, in the place of the file.
        """
        clock, left = asyncio.get_running_loop().time, DOWNLOAD_LIMIT.total_seconds()

        async def wait(work: Awaitable[_T]) -> _T:
            nonlocal left
            began = clock()
            try:
                async with asyncio.timeout(left):
                    return await work
            except (httpx.ConnectError, httpx.ConnectTimeout):
                raise SlackError("no_connection") from None
            except (httpx.HTTPError, TimeoutError):
                raise SlackError("no_clear_answer") from None
            finally:
                left -= clock() - began

        async def pieces(answer: httpx.Response) -> AsyncIterator[bytes]:
            # As sent: a small compressed answer cannot become a large one.
            seen, arriving = 0, answer.aiter_raw(FILE_PIECE)
            while (piece := await wait(anext(arriving, None))) is not None:
                seen += len(piece)
                if seen > settings.bridge_attachment_max_bytes:
                    raise SlackError("file_too_large")
                yield piece
            if seen != file.size:
                raise SlackError("no_clear_answer")

        waits = httpx.Timeout(left, connect=5)
        async with httpx.AsyncClient(follow_redirects=False, timeout=waits, transport=self._file_transport) as http:
            try:
                request = http.build_request("GET", file.address, headers={"Accept-Encoding": "identity"})
            except (httpx.InvalidURL, UnicodeEncodeError):  # the second one for half of a surrogate pair
                raise SlackError("foreign_file_address") from None
            # The address that is really used, right before it gets the token.
            if not str(request.url).startswith(_FILES):
                raise SlackError("foreign_file_address")
            request.headers["Authorization"] = f"Bearer {self._bot_token}"
            answer = await wait(http.send(request, stream=True))
            try:
                if answer.status_code == 429:
                    raise _rate_limited(answer)
                if answer.status_code != 200:
                    refused = answer.is_redirect or answer.status_code in (401, 403, 404)
                    raise SlackError("file_refused" if refused else "no_clear_answer")
                if answer.headers.get("Content-Type", "").partition(";")[0].strip().lower() == "text/html":
                    raise SlackError("file_refused")
                async with aclosing(pieces(answer)) as arriving:
                    yield arriving
            finally:
                await answer.aclose()

    async def upload_file(self, file: BinaryIO, *, name: str, size: int) -> Prepared | Retry | Refused:
        """Give Slack the bytes of an image. Each call is a new upload, and nobody sees it before ``share_file``.

        The owner can see the name, so it must be one that the factory made.
        """
        try:
            place = await self._call("files.getUploadURLExternal", self._bot_token, filename=name, length=str(size))
            file_id, address = place.get("file_id"), place.get("upload_url")
            if not isinstance(file_id, str) or not _FILE_ID.fullmatch(file_id) or not isinstance(address, str):
                raise SlackError("no_clear_answer")
            await self._send_bytes(address, file, size)
        except SlackError as error:
            meaning = _meaning(error)
            return Retry(None) if isinstance(meaning, Unclear) else meaning
        return Prepared(file_id)

    async def _send_bytes(self, address: str, file: BinaryIO, size: int) -> None:
        """Only to the host of Slack's files, and without the token. The address is a secret: never log it."""
        async def pieces() -> AsyncIterator[bytes]:
            left = size
            while piece := await asyncio.to_thread(file.read, FILE_PIECE):
                left -= len(piece)
                if left < 0:
                    break
                yield piece
            if left:  # not the file that Slack was told about
                raise SlackError("no_clear_answer")

        if not address.startswith(_FILES):
            raise SlackError("foreign_file_address")
        limit = UPLOAD_LIMIT.total_seconds()
        waits = httpx.Timeout(limit, connect=5)
        headers = {"Content-Type": "application/octet-stream", "Content-Length": str(size)}
        try:
            async with asyncio.timeout(limit), httpx.AsyncClient(
                    follow_redirects=False, timeout=waits, transport=self._file_transport) as http:
                try:
                    request = http.build_request("POST", address, content=pieces(), headers=headers)
                except UnicodeEncodeError:  # half of a surrogate pair
                    raise SlackError("foreign_file_address") from None
                # The address that is really used, right before it gets the bytes.
                if not str(request.url).startswith(_FILES):
                    raise SlackError("foreign_file_address")
                answer = await http.send(request)
        except httpx.InvalidURL:
            raise SlackError("foreign_file_address") from None
        except (httpx.HTTPError, TimeoutError):
            raise SlackError("no_clear_answer") from None
        if answer.status_code == 429:
            raise _rate_limited(answer)
        if answer.status_code != 200:
            raise SlackError("no_clear_answer")

    async def share_file(self, channel: str, file_id: str) -> Sent | Retry | Unclear | Refused:
        """Show an uploaded file in the chat. Never ask again for the same file: after ``Retry``, upload a new one.

        A yes is enough, although it does not say where the file is. Only after ``Unclear``, use ``find_file``.
        """
        try:
            body = await self._call("files.completeUploadExternal", self._bot_token, SHARE_LIMIT,
                                    files=json.dumps([{"id": file_id}]), channel_id=channel)
        except SlackError as error:
            return _meaning(error)
        shared = body.get("files")
        if isinstance(shared, list) and any(isinstance(file, dict) and file.get("id") == file_id for file in shared):
            return Sent(file_id, _utc_now())
        return Unclear()

    async def find_file(self, channel: str, file_id: str) -> Sent | None:
        """The proof that the file is in this chat. None is "no proof", and never "not shared".

        Slack shows the share a moment later. Before that, it calls the file deleted. So no answer ends the search.
        """
        clock = asyncio.get_running_loop().time
        end = clock() + SEEN_LIMIT.total_seconds()
        try:
            async with asyncio.timeout_at(end):
                while True:
                    pause = SEEN_PAUSE.total_seconds()
                    try:
                        body = await self._call("files.info", self._bot_token, file=file_id)
                        if _is_shared(body.get("file"), file_id, channel):
                            return Sent(file_id, _utc_now())
                    except SlackError as error:
                        pause = max(pause, error.after_seconds or 0)
                    if clock() + pause >= end:
                        return None
                    await asyncio.sleep(pause)
        except TimeoutError:
            return None
