"""The calls to Slack's Web API that the chat needs.

An error carries a fixed code: no token, no address and no text of an answer.
"""
import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx

from app.services.conversation.channels import Refused, Retry, Sent, Unclear

# These libraries write addresses and headers to the log at lower levels.
for _library in ("httpx", "httpcore"):
    logging.getLogger(_library).setLevel(logging.WARNING)

CALL_LIMIT = timedelta(seconds=15)
FIND_LIMIT = timedelta(seconds=30)
HISTORY_PAGES = 5
PART_EVENT = "synth_city_part"
TOKEN_REFUSED = frozenset({"invalid_auth", "account_inactive", "token_revoked", "not_allowed_token_type"})
_NOT_ACCEPTED = frozenset({"no_connection", "ratelimited", "rate_limited"})  # Slack has two names for it
# At an internal or fatal error, a part of the work can be done. An unavailable service does not say what it did.
_UNCLEAR = frozenset({"no_clear_answer", "internal_error", "fatal_error", "service_unavailable"})
_KNOWN = TOKEN_REFUSED | _NOT_ACCEPTED | _UNCLEAR | {
    "access_denied", "channel_not_found", "is_archived", "missing_scope", "msg_too_long", "no_permission", "not_authed",
    "not_in_channel", "restricted_action", "team_added_to_org", "token_expired",
}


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


def _time_of(ts: object) -> datetime | None:
    """The time in a message id, in UTC. Its microseconds keep the order, so it is never a float."""
    if not isinstance(ts, str) or not re.fullmatch(r"[0-9]{1,10}\.[0-9]{6}", ts):
        return None
    seconds, micros = ts.split(".")
    return datetime(1970, 1, 1) + timedelta(seconds=int(seconds), microseconds=int(micros))


def _is_slack_address(address: object) -> bool:
    try:
        parts = urlsplit(address) if isinstance(address, str) else None
        return parts is not None and parts.scheme == "wss" and bool(
            re.fullmatch(r"([a-z0-9-]+\.)*slack\.com", parts.hostname or ""))
    except ValueError:
        return False


class SlackClient:
    def __init__(self, bot_token: str, app_token: str, *, api_url: str = "https://slack.com/api"):
        self._bot_token, self._app_token, self._api_url = bot_token, app_token, api_url
        self._identity: SlackIdentity | None = None

    async def _call(self, method: str, token: str, **fields: str) -> dict:
        try:
            limit = CALL_LIMIT.total_seconds()
            waits = httpx.Timeout(limit, connect=5)
            async with asyncio.timeout(limit), httpx.AsyncClient(follow_redirects=False, timeout=waits) as http:
                answer = await http.post(
                    f"{self._api_url}/{method}", data=fields, headers={"Authorization": f"Bearer {token}"})
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise SlackError("no_connection") from None
        except (httpx.HTTPError, TimeoutError):
            raise SlackError("no_clear_answer") from None
        if answer.status_code == 429:
            seconds = answer.headers.get("Retry-After", "")
            raise SlackError("ratelimited", float(seconds) if re.fullmatch(r"[0-9]{1,6}", seconds) else None)
        try:
            body = answer.json()
        except ValueError:
            body = None
        if answer.status_code != 200 or not isinstance(body, dict):
            raise SlackError("no_clear_answer")
        if body.get("ok") is not True:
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

    async def post_message(self, channel: str, text: str, *, part_key: str) -> Sent | Retry | Unclear | Refused:
        """Send the text as it is: no markup, no mention, no preview of a link."""
        metadata = {"event_type": PART_EVENT, "event_payload": {"part_key": part_key}}
        plain = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        try:
            body = await self._call(
                "chat.postMessage", self._bot_token, channel=channel, text=plain, metadata=json.dumps(metadata),
                mrkdwn="false", unfurl_links="false", unfurl_media="false")
        except SlackError as error:
            if error.code in _NOT_ACCEPTED:
                return Retry(error.after_seconds)
            return Unclear() if error.code in _UNCLEAR else Refused(error.code)
        sent_at = _time_of(body.get("ts"))
        return Sent(body["ts"], sent_at) if sent_at else Unclear()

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
