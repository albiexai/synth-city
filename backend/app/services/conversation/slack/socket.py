"""The connection over which Slack sends events. Slack repeats an event until we acknowledge it.

The two tokens can belong to different apps by mistake. `hello` names the app of the app-level token. An event names
the bot for which Slack sends it. Only when that is the bot of the bot token are both tokens proved to be of one app.
The adapter has a second proof, for sending only.
"""
import asyncio
import json
import logging
import random
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

from websockets.asyncio.client import ClientConnection
from websockets.asyncio.client import connect as websocket_connect
from websockets.protocol import State

from app.services.conversation import channels
from app.services.conversation.channels import ChannelStatus
from app.services.conversation.slack.client import TOKEN_REFUSED, SlackClient, SlackError, SlackIdentity

logger = logging.getLogger(__name__)
# The library writes frames, headers and addresses to the log at lower levels.
logging.getLogger("websockets").setLevel(logging.WARNING)
RECONNECT_WAITS = (1, 2, 5, 10, 30, 60)  # seconds
HELLO_LIMIT = timedelta(seconds=10)
STEADY = timedelta(seconds=30)  # after a connection of this length, the waits begin again at the shortest
Handle = Callable[[dict, bool], Awaitable[None]]  # the event, and whether Slack marked it as a repeat
_STOP = TOKEN_REFUSED | {"tokens_of_two_apps"}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class _Connect(websocket_connect):
    def process_redirect(self, exc: Exception) -> Exception:
        """Follow no redirect: the new address would pass by the check for Slack's own hosts."""
        return exc


async def connect(address: str) -> ClientConnection:
    # Without a limit on the queue, a close by Slack is seen at once, also behind unread frames.
    return await _Connect(address, open_timeout=10, close_timeout=2, max_queue=None)


def _json(frame: str | bytes) -> dict:
    try:
        value = json.loads(frame)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise SlackError("unreadable_frame")
    return value


def _wait(attempt: int, at_least: float = 0.0) -> float:
    return max(RECONNECT_WAITS[min(attempt, len(RECONNECT_WAITS)) - 1], at_least) * random.uniform(1, 1.25)


class SlackSocket:
    """One connection at a time, for one pair of tokens. A new pair needs a new object."""

    def __init__(self, client: SlackClient, *, connect: Callable[[str], Awaitable[ClientConnection]] = connect,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 clock: Callable[[], float] = time.monotonic, now: Callable[[], datetime] = _utc_now):
        self._client, self._connect, self._sleep, self._clock, self._now = client, connect, sleep, clock, now
        self._account: tuple[SlackIdentity, str] | None = None
        self._proved = False
        self._opened_at: float | None = None
        self._report("off")

    def _report(self, state: str, code: str | None = None, *, again: bool = False) -> None:
        old = getattr(self, "status", None)
        since = old.since if old and old.state == state and not again else self._now()
        self.status = ChannelStatus(state, since, code)
        channels.set_status("slack", self.status)

    @property
    def connected_since(self) -> datetime | None:
        """The start of the present connection, or the last event since then that was lost or not stored.

        A planned change to a new connection does not move it.
        """
        return self.status.since if self.status.state == "connected" else None

    @property
    def account(self) -> tuple[SlackIdentity, str] | None:
        """The bot and the app. After each change it is another object, also when the first account comes back."""
        return self._account

    @property
    def account_key(self) -> str | None:
        """The workspace and the app. Another app has other chats, so a link does not pass to it."""
        return f"{self._account[0].team_id}:{self._account[1]}" if self._account else None

    async def run(self, handle: Handle) -> None:
        """Pass each event to `handle`, which stores it. Returns only when Slack refuses the tokens."""
        failures = 0
        try:
            while True:
                self._report("connecting", self.status.last_error_code)
                self._opened_at, at_least = None, 0.0
                try:
                    await self._serve(handle)
                except SlackError as error:
                    code, at_least = error.code, error.after_seconds or 0.0
                except Exception as error:  # no surprise in an answer may end the chat
                    logger.info("The connection to Slack ended (%s).", type(error).__name__)
                    code = "connection_lost"
                if code in _STOP:
                    logger.warning("Slack is off: %s.", code)
                    self._report("refused", code)
                    return
                self._report("connecting", code)
                failures = 0 if self._is_steady() else failures
                failures += 1
                await self._sleep(_wait(failures, at_least))
        finally:
            if self.status.state != "refused":
                self._report("off")

    def _is_steady(self) -> bool:
        return self._opened_at is not None and self._clock() - self._opened_at >= STEADY.total_seconds()

    async def _serve(self, handle: Handle) -> None:
        identity = await self._client.auth_test()
        current = await self._open(identity, None)
        early = 0  # planned changes in a row that came soon after the connection began
        try:
            while True:
                while await self._take(current, handle):
                    pass
                early = 0 if self._is_steady() else early + 1
                if early > 1:
                    await self._wait_while_open(current, _wait(early - 1))
                old, current = current, await self._open(identity, current)
                await old.close()
        finally:
            await current.close()

    async def _wait_while_open(self, connection: ClientConnection, seconds: float) -> None:
        """Slack asks for new connections again and again. Slow down, but keep the one that we have."""
        waits = [asyncio.ensure_future(self._sleep(seconds)), asyncio.ensure_future(connection.wait_closed())]
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()
        if connection.state is not State.OPEN:
            raise SlackError("connection_lost")

    async def _open(self, identity: SlackIdentity, old: ClientConnection | None) -> ClientConnection:
        connection = await self._connect(await self._client.open_connection())
        try:
            async with asyncio.timeout(HELLO_LIMIT.total_seconds()):
                hello = _json(await connection.recv())
            info = hello.get("connection_info")
            app_id = info.get("app_id") if hello.get("type") == "hello" and isinstance(info, dict) else None
            if not isinstance(app_id, str) or not app_id:
                raise SlackError("hello_without_app")
        except BaseException:
            await connection.close()
            raise
        same_account = self._account == (identity, app_id)
        if not same_account:
            self._account, self._proved = (identity, app_id), False
        no_gap = same_account and old is not None and old.state is State.OPEN
        self._opened_at = self._clock()
        self._report("connected", None if self._proved else "app_not_confirmed", again=not no_gap)
        return connection

    async def _take(self, connection: ClientConnection, handle: Handle) -> bool:
        """Handle one frame. False when Slack asks for a new connection."""
        envelope = _json(await connection.recv())
        kind, envelope_id = envelope.get("type"), envelope.get("envelope_id")
        logger.info("Slack envelope: %s", kind if kind in ("events_api", "disconnect", "hello") else "other")
        if kind == "disconnect":
            return False
        if not isinstance(envelope_id, str):
            return True
        payload, repeat = envelope.get("payload"), envelope.get("retry_attempt")
        if kind == "events_api" and isinstance(payload, dict) and self._is_ours(payload):
            try:
                # Slack does not document the mark. An odd one means nothing, or it could stop the whole chat.
                await handle(payload, type(repeat) is int and repeat > 0)
            except Exception as error:
                logger.warning("A Slack event was not stored (%s). Slack sends it again.", type(error).__name__)
                # Slack stops after some repeats. The event can be a "no", so a later "yes" must not count.
                self._report("connected", self.status.last_error_code, again=True)
                return True
        await connection.send(json.dumps({"envelope_id": envelope_id}))
        return True

    def _is_ours(self, payload: dict) -> bool:
        """The event is for this workspace and app, and the two tokens are proved to be of one app."""
        identity, app_id = self._account
        if payload.get("team_id") != identity.team_id or payload.get("api_app_id") != app_id:
            return False
        entries = payload.get("authorizations")
        bots = {
            entry.get("user_id") for entry in (entries if isinstance(entries, list) else ())
            if isinstance(entry, dict) and entry.get("is_bot") is True and entry.get("team_id") == identity.team_id
            and entry.get("is_enterprise_install") is not True and isinstance(entry.get("user_id"), str)
        }
        if bots - {identity.bot_user_id}:
            raise SlackError("tokens_of_two_apps")
        if bots and not self._proved:
            self._proved = True
            self._report("connected")
        event = payload.get("event")
        if isinstance(event, dict) and event.get("type") == "reaction_added" and (
                event.get("user") == identity.bot_user_id):
            return False  # Our own eyes, not an act of a person. Nothing of the owner is lost, so this is no gap.
        if not self._proved:  # Slack does not repeat this event, so what the owner wrote is lost: a gap
            self._report("connected", "app_not_confirmed", again=True)
        return self._proved
