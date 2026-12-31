"""Type one chat message into a Supervisor's terminal as one operation (CV-R4b, #2746; clean-up CV-R4c, #2747).

``PaneHub.deliver_chat`` calls this and holds the hub's lock, so the owner's keystrokes wait until it ends.
Every doubt ends without a paste or without the Enter. The Enter is pressed once: a second one can answer a prompt.

The times come from docs/superpowers/spikes/2026-12-24-supervisor-chat-input.md. No result has chat text.
"""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal

from sqlalchemy import Row, select

from app.models.database import SupervisorWriterReservation as Reservation
from app.services import factory_audit_service as audit
from app.services.conversation.tasks import to_the_end

from . import writer
from .chat_screen import MIN_WIDTH, box_holds, read_chat_screen, sent_after_enter
from .pane_tmux import BracketedPasteOff, PaneInputRefused, PaneTmux, clean_chat_text, paste_block, send_input

if TYPE_CHECKING:
    from .pane_hub import _Pane

logger = logging.getLogger(__name__)

OPERATION_SECONDS = 8
# After that. A reservation that could not be released ends when it has no heartbeat for WRITER_TIMEOUT_SECONDS.
CLEAN_UP_SECONDS = 2
KEYSTROKE_PAUSE_SECONDS = 60
TEXT_SHOWS_SECONDS = 3
SENT_SECONDS = 2
READ_PAUSE_SECONDS = 0.05
# Codex holds a new prompt back for one second after a paste. A later Enter can answer that prompt.
ENTER_WITHIN_SECONDS = {"codex-cli": 0.8}
_STATE = "#{pane_in_mode} #{pane_width} #{pane_height} #{bracket_paste_flag} #{version}"
_pause = asyncio.sleep


@dataclass(frozen=True)
class DeliveryResult:
    # wait: the message was never reserved. not_written: it was, and nothing was pasted.
    # unclear: it was possibly pasted, and nothing proves that it was sent.
    outcome: Literal["wait", "not_written", "delivered", "unclear"]
    reason: str
    # The terminal's width, the tmux version, or why a pasted text got no Enter.
    detail: str | None = None


@dataclass
class DeliveryProgress:
    """How far the delivery came. The caller can read it after a cancellation too."""
    reserved: bool = False
    paste_started: bool = False


def stopped(progress: DeliveryProgress, reason: str, detail: str | None = None) -> DeliveryResult:
    outcome = "unclear" if progress.paste_started else "not_written" if progress.reserved else "wait"
    return DeliveryResult(outcome, reason, detail)


@dataclass(frozen=True)
class _Look:
    mode: str
    width: str
    height: str
    bracketed: bool
    version: str
    screen: str = field(repr=False)


async def _read_pane(pane: _Pane) -> _Look:
    """The state of the pane and its screen, in one tmux command."""
    target = pane.bound.pane_id
    output = await pane.command(f"display-message -p -t {target} '{_STATE}' ; capture-pane -p -e -t {target}")
    state, _, screen = output.decode("utf-8", "replace").partition("\n")
    # Before tmux 3.7 the sign of bracketed paste is empty.
    mode, width, height, sign, version = (state.split(" ", 4) + [""] * 5)[:5]
    return _Look(mode, width, height, sign == "1", version, screen)


async def _read_holder(sessions: Callable, session_id: int) -> Row | None:
    """The live reservation of the session, whoever holds it."""
    async with sessions() as db:
        alive = datetime.utcnow() - timedelta(seconds=writer.WRITER_TIMEOUT_SECONDS)
        return (await db.execute(select(Reservation.id, Reservation.holder_kind, Reservation.holder_ref).where(
            Reservation.supervisor_session_id == session_id, Reservation.released_at.is_(None),
            Reservation.heartbeat_at >= alive))).one_or_none()


def _in_use(held: Row | None, idle_seconds: float) -> bool:
    """Somebody writes in the terminal now. An open terminal without a key for a minute does not count."""
    return held is not None and (held.holder_kind != "terminal" or idle_seconds < KEYSTROKE_PAUSE_SECONDS)


# Claude Code's prompt above text in the input line: its own rule, no output ("●") below it, and this row at its end.
_RULE_ROW = re.compile(rf"(?:\x1b\[[0-9;]*m)*─{{{MIN_WIDTH},}}")
_HINT_ROW = re.compile(r"  \x1b\[38;[0-9;]+mSend or clear your message to answer · ctrl\+s to stash\x1b\[39m$")
_OUTPUT_ROW = re.compile(r"(?:\x1b\[[0-9;]*m)*●")


def _prompt_over_text(provider: str, screen: str) -> bool:
    rows = screen.split("\n")
    rules = [index for index, row in enumerate(rows) if _RULE_ROW.match(row)]
    if provider != "claude-code" or len(rules) < 3:
        return False
    prompt = rows[rules[-3] + 1:rules[-2]]  # The last two rules are the ones of the input line.
    return len(prompt) > 2 and bool(_HINT_ROW.match(prompt[-2])) and not any(map(_OUTPUT_ROW.match, prompt))


@dataclass(frozen=True)
class PromptLook:
    open: bool | None  # None: the screen proves neither a prompt nor its end
    in_use: bool = False


async def look_for_prompt(pane: _Pane, *, sessions: Callable, provider: str, idle_seconds: float) -> PromptLook:
    """Only read whether the harness waits at a prompt. The screen comes last, so it is the newest."""
    in_use = _in_use(await to_the_end(_read_holder(sessions, pane.bound.session_id)), idle_seconds)
    look = await _read_pane(pane)
    if look.mode != "0" or not look.width.isdecimal() or int(look.width) < MIN_WIDTH:
        return PromptLook(None, in_use)
    shown = read_chat_screen(provider, look.screen)
    if shown.kind != "prompt":
        return PromptLook(None if shown.kind == "unknown" else False, in_use)
    # The reader doubts early, for the delivery: above the input line, the Supervisor's own text can look like a prompt.
    # ``menu`` is a prompt that the reader does not know.
    proven = shown.prompt != "menu" and (shown.box is None or _prompt_over_text(provider, look.screen))
    return PromptLook(True if proven else None, in_use)


@dataclass
class _PasteTmux:
    """Notes when the paste has failed and deletes its buffer. The clean-up must not stop that."""
    tmux: PaneTmux
    deleting: bool = False

    async def run(self, *args: str, stdin: bytes | None = None) -> tuple[int, bytes]:
        self.deleting = args[0] == "delete-buffer"
        return await self.tmux.run(*args, stdin=stdin)


@dataclass(repr=False)
class ChatDelivery:
    pane: _Pane
    tmux: PaneTmux
    sessions: Callable
    clock: Callable[[], float]
    last_input_at: float
    provider: str
    holder_ref: str
    reserve: Callable[[], Awaitable[str | None]]
    recheck: Callable[[], Awaitable[str | None]]
    progress: DeliveryProgress
    # Two steps can take effect after a cancellation. As tasks of their own, the clean-up can still end them.
    _taking: asyncio.Task | None = field(default=None, init=False)
    _pasting: asyncio.Task | None = field(default=None, init=False)
    _paste_tmux: _PasteTmux | None = field(default=None, init=False)
    _size: tuple[str, str] | None = field(default=None, init=False)  # at the empty line; None after another size

    async def run(self) -> DeliveryResult:
        try:
            async with asyncio.timeout(OPERATION_SECONDS):
                return await self._with_writer()
        except TimeoutError:
            return self._stop("timeout")
        finally:
            await self._clean_up()

    async def _clean_up(self) -> None:
        """Delete the paste buffer and release the own reservation, also when the caller is cancelled again.

        A failure does not change the result. What is not done at the limit is stopped, so nothing runs on after it.
        """
        work = []
        if self._pasting and not self._pasting.done():
            if not self._paste_tmux.deleting:
                self._pasting.cancel()  # This ends its tmux process. Then it deletes its buffer.
            work.append(self._pasting)
        if self._taking:
            work += [self._taking, asyncio.create_task(self._release(self._taking))]
        clock, cancelled = asyncio.get_running_loop().time, None
        ends = clock() + CLEAN_UP_SECONDS
        while (pending := {task for task in work if not task.done()}) and (left := ends - clock()) > 0:
            try:
                await asyncio.wait(pending, timeout=left)
            except asyncio.CancelledError as again:
                cancelled = again
        if pending:
            logger.warning("A chat delivery could not delete its buffer or release its reservation in time")
        for task in pending:
            task.cancel()
        if cancelled:
            raise cancelled

    async def _release(self, taking: asyncio.Task) -> None:
        try:
            await asyncio.wait({taking})  # Its row can appear after the cancellation.
            async with self.sessions() as db:
                await writer.release_ref(db, self.pane.bound.session_id, holder_ref=self.holder_ref, reason="done",
                                         now=datetime.utcnow(), actor=audit.derive_actor(actor_kind="system"))
        except Exception as error:
            logger.warning("A chat delivery could not release its reservation: %s", type(error).__name__)

    def _stop(self, reason: str, detail: str | None = None) -> DeliveryResult:
        return stopped(self.progress, reason, detail)

    async def _with_writer(self) -> DeliveryResult:
        """Wait without a write to the database. Then borrow the owner's reservation or take one."""
        held = await to_the_end(self._held())
        if _in_use(held, self.clock() - self.last_input_at):
            return self._busy(held.holder_kind)
        if blocked := self._blocked(await self._look()):
            return self._stop(*blocked)
        if held:
            return await self._deliver(held.id, held.holder_ref)
        self._taking = asyncio.create_task(self._take())
        try:
            taken = await asyncio.shield(self._taking)
        except writer.WriterBusy as busy:
            return self._busy(busy.kind)
        return await self._deliver(taken.reservation.id, self.holder_ref)

    async def _held(self) -> Row | None:
        return await _read_holder(self.sessions, self.pane.bound.session_id)

    async def _take(self) -> writer.Acquired:
        async with self.sessions() as db:
            return await writer.acquire(
                db, session_id=self.pane.bound.session_id, holder_kind="chat", holder_ref=self.holder_ref, user_id=None,
                now=datetime.utcnow(), actor=audit.derive_actor(actor_kind="system"))

    def _busy(self, kind: str | None) -> DeliveryResult:
        return self._stop("typing" if kind == "terminal" else kind or "writer_busy")

    async def _deliver(self, reservation_id: int, holder_ref: str) -> DeliveryResult:
        async def is_live() -> bool:
            async with self.sessions() as db:
                return await writer.is_live(db, reservation_id, holder_ref=holder_ref, now=datetime.utcnow())

        async def refused() -> str | None:
            return await self.recheck() or (None if await to_the_end(is_live()) else "writer_lost")

        progress = self.progress
        progress.reserved = True
        text = await self.reserve()
        if text is None:
            progress.reserved = False
            return self._stop("not_now")
        text = clean_chat_text(text)
        empty = await self._look()
        if blocked := self._blocked(empty):
            return self._stop(*blocked)
        self._size = empty.width, empty.height
        if reason := await refused():
            return self._stop(reason)
        progress.paste_started = True
        pasted_at = self.clock()
        try:
            self._paste_tmux = _PasteTmux(self.tmux)
            self._pasting = asyncio.create_task(paste_block(self._paste_tmux, self.pane.bound, text))
            await asyncio.shield(self._pasting)
        except BracketedPasteOff as off:
            progress.paste_started = False  # tmux itself says that it did not paste
            return self._stop("no_bracketed_paste", f"tmux {off.tmux_version}")
        except writer.WriterLost:
            progress.paste_started = False  # refused before tmux got the paste
            return self._stop("writer_lost")
        except (PaneInputRefused, OSError):
            return self._left(await self._look(), "input_refused")

        enter_by = pasted_at + ENTER_WITHIN_SECONDS.get(self.provider, TEXT_SHOWS_SECONDS)
        equal_reads = 0
        while True:
            look = await self._look_until(enter_by)
            if look is None:
                return self._left(await self._look(), "no_match")
            equal_reads = equal_reads + 1 if self._holds(look, text) else 0
            if equal_reads == 2:
                break
            await _pause(READ_PAUSE_SECONDS)
        # The screen comes last: a prompt can open while the database answers.
        reason = await refused()
        before = await self._look_until(enter_by)
        # Reading a large screen takes time, so the limit counts again after it (#3673).
        if reason or before is None or not self._holds(before, text) or self.clock() > enter_by:
            return self._left(before or await self._look(), reason or "no_match")
        try:
            await send_input(self.tmux, self.pane.bound, [("key", "Enter")])
        except writer.WriterLost:
            return self._left(await self._look(), "writer_lost")
        except (PaneInputRefused, OSError):
            return self._left(await self._look(), "input_refused")

        sent_by = self.clock() + SENT_SECONDS
        while True:
            after = await self._look_until(sent_by)
            if after is None:
                return self._left(await self._look(), "no_proof")
            if after.mode == "0" and sent_after_enter(
                    self.provider, before.screen, after.screen, text, line_was_empty=True,
                    same_size=self._size is not None):
                return DeliveryResult("delivered", "sent")
            await _pause(READ_PAUSE_SECONDS)

    async def _look_until(self, deadline: float) -> _Look | None:
        """None when the screen came too late. It is no proof then, also when it shows the right thing."""
        try:
            async with asyncio.timeout(max(0, deadline - self.clock())):
                look = await self._look()
        except TimeoutError:
            return None
        return look if self.clock() <= deadline else None

    async def _look(self) -> _Look:
        return await _read_pane(self.pane)

    def _blocked(self, look: _Look) -> tuple[str, str | None] | None:
        """Why nothing may be typed now. None only for a proven empty line that takes a block."""
        shown = read_chat_screen(self.provider, look.screen)
        if look.mode == "1":
            return "copy_mode", None
        if look.mode != "0" or not look.width.isdecimal():
            return "unknown_screen", None
        if int(look.width) < MIN_WIDTH:
            return "narrow_terminal", look.width
        if shown.kind != "empty_input":
            return {"prompt": f"prompt_{shown.prompt}", "unknown": "unknown_screen"}.get(shown.kind, shown.kind), None
        return None if look.bracketed else ("no_bracketed_paste", f"tmux {look.version}")

    def _holds(self, look: _Look, text: str) -> bool:
        """For each look from the paste to the Enter. A full line of Codex counts only while none has another size.
        Two things are not seen: a resize that is undone between two looks, and one before the look at the empty
        line when Codex has not drawn again yet. The whole text and the height of a full line are needed then too.
        """
        if (look.width, look.height) != self._size:
            self._size = None
        return look.mode == "0" and box_holds(
            self.provider, look.screen, text, line_was_empty=True, same_size=self._size is not None)

    def _left(self, look: _Look, why: str) -> DeliveryResult:
        """After the paste. The owner must know when the text is still in the input line."""
        if read_chat_screen(self.provider, look.screen).box:
            return self._stop("text_left_in_line", why)
        blocked = self._blocked(look)
        return self._stop(blocked[0], blocked[1] or why) if blocked else self._stop(why)
