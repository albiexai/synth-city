"""Detect a wake prompt left unsent in a pane's input box, and submit it with Enter only (#1061).

A wake types the prompt into the pane and then presses Enter. Sometimes the text is typed but the Enter
does not land, so the text sits in the input box and the member never sees a wake.

``unsent_wake_prompt_visible`` is a pure check of a captured screen. It reads only the active input box at
the bottom, never the scrollback, and it answers True only when the whole box is wake text of ours. A partial
text, the prompt plus other text, an empty box, a placeholder, a paste placeholder or the prompt only in
scrollback all answer False: a false negative costs nothing, an Enter on something else does.

The send itself uses the same reader (#3502). ``look_before_typing`` types nothing onto a person's text or an
open question. ``wait_for_text`` and ``require_safe_enter`` hold the Enter until the box holds the whole wake
text. A screen that is not recognised keeps the send of before: one Enter after a fixed wait.

``submit_unsent_wake_prompt`` sends one Enter after the same identity checks the wake transport makes, and
never types text.

``follow_up_wake`` runs it after an ordinary wake that sent its Enter (#2725). Before each press it reads again,
in a new database session, that the wake is still wanted: the same pane is still the member's wake target, there
is still unread or pending Mail, and nothing pauses or holds the factory. It sends at most one Enter, and only
within 15 seconds of the wake's own. A wake that came with its caller's own guard gets no follow-up, because
that guard cannot be asked again later.

Limits, point in time: the text can change between the last capture and the Enter. A paste label is accepted
only inside the send that typed into an empty box. A harness without a box reader is not read at all.
"""
from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from typing import Callable, Sequence

from sqlalchemy import select

from app.models.database import AgentTeamPreset, GithubWorkItem, MailTeamMember, MailWakeAttempt
from app.services.agent_mail_service import INBOX_CHECK_PROMPT, MailWakeError, agent_mail_service
from app.services.github_coordination_service import hold_code
from app.services.owner_observation_pause import blocking_observation_wait
from app.services.supervisor_sessions import chat_screen
from app.utils import peer_process

logger = logging.getLogger(__name__)

# Seconds after the wake's Enter at which the input line is read again, and from which on no Enter is sent.
# The last read starts a second early, so that its two captures fit before the cutoff.
RESUBMIT_DELAYS_SECONDS = (2, 5, 14)
RESUBMIT_CUTOFF_SECONDS = 15

SUPPORTED_PROVIDERS = {"claude-code", "codex-cli"}
MAX_SCREEN_CHARS = 65536
# The pause between the two captures. Text that is still there after it is not being typed right now.
RECHECK_DELAY_SECONDS = 0.25
# Before the wake's Enter: how long to wait for the typed text, how often to look, and the short moment after.
ENTER_WAIT_LIMIT_SECONDS = 5.0
ENTER_POLL_SECONDS = 0.1
ENTER_SETTLE_SECONDS = 0.3
MAX_TYPED_PER_PANE = 8

# The wake texts typed into each pane process since its box was last read empty. They are the only proof that
# a text in a box is ours. Memory only: after a restart only the standard inbox text counts.
_typed: dict[tuple, list[str]] = {}
_unrecognised_sends = 0

_OSC = re.compile(r"\x1b\][^\x07]*(?:\x07|\x1b\\)")
_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_RULE = re.compile(r"^[─━]{10,}$")
# The Codex footer: two spaces, then a status text with " · " in it (model and folder).
_CODEX_FOOTER = re.compile(r"^ {2}\S.*\s·\s\S")
# Codex 0.180.0 may add one line under the footer, further right: the number of its warnings.
_CODEX_WARNING = re.compile(r"^ {3,}⚠ \d{1,3} warnings? · f2 to view$")
# A working harness shows "esc to interrupt" near the input box. A busy screen is not read: fail closed.
_BUSY = re.compile(r"esc to interrupt", re.IGNORECASE)
_BUSY_LOOKBACK_LINES = 15
# Below the Claude Code input box sit at most a few status lines. Anything deeper is not the active box.
_CLAUDE_STATUS_LINES = 3


def _collapse(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").split())


def _plain_lines(screen: str) -> list[str]:
    plain = _CSI.sub("", _OSC.sub("", screen))
    lines = [line.rstrip() for line in plain.splitlines()]
    while lines and not lines[-1]:
        lines.pop()
    return lines


def _claude_box(lines: list[str]) -> tuple[int, int, str] | None:
    """The Claude Code input box, between the last two rule lines: its first and end line, and its text."""
    rules = [index for index, line in enumerate(lines) if _RULE.match(line.strip())]
    if len(rules) < 2:
        return None
    top, bottom = rules[-2], rules[-1]
    if len(lines) - 1 - bottom > _CLAUDE_STATUS_LINES:
        return None  # the last rules are in the scrollback, not around the active box
    box = lines[top + 1:bottom]
    if not box or not box[0].startswith("❯"):
        return None
    return top + 1, bottom, " ".join([box[0][1:]] + [line.strip() for line in box[1:]])


def _codex_box(lines: list[str]) -> tuple[int, int, str] | None:
    """The Codex input box, the last prompt line and its indented continuation lines: first and end line, text."""
    starts = [index for index, line in enumerate(lines) if line.startswith("›")]
    if not starts:
        return None
    start = starts[-1]
    end = start + 1
    while end < len(lines) and lines[end].strip() and lines[end].startswith("  "):
        end += 1
    # Positive evidence of an active composer, in one of two shapes with nothing else below it. 0.159.2: the box,
    # one blank line, one footer line. 0.180.0: a rule, the box, a rule, the footer, at most one warning line.
    # Anything else (history, output, a missing or unknown footer) is not an input box. Fail closed.
    tail = lines[end:]
    blank_then_footer = len(tail) == 2 and not tail[0].strip() and _CODEX_FOOTER.match(tail[1])
    # An early Enter leaves empty lines at the end of the box, above the lower rule (#3502).
    while tail and not tail[0]:
        tail = tail[1:]
    between_rules = (  # for a box on the first line, lines[start - 1] is the last line, which is never a rule
        _RULE.match(lines[start - 1]) and len(tail) in (2, 3) and _RULE.match(tail[0])
        and _CODEX_FOOTER.match(tail[1]) and all(_CODEX_WARNING.match(line) for line in tail[2:])
    )
    if not (blank_then_footer or between_rules):
        return None
    return start, end, " ".join([lines[start][1:]] + [line.strip() for line in lines[start + 1:end]])


def _compact(text: str) -> str:
    """Without any space: the box wraps a long word in the middle."""
    return "".join(text.split())


def read_box(provider: str, screen: str) -> tuple[str, str, int]:
    """What the input box holds, from `capture-pane -p -e`: a kind, its text and its first line.

    The kind is "empty", "text", "blocked" (an open question or menu, or a shell line) or "unknown" (no input
    box is recognised). The styles matter: a dimmed hint in an empty box is not text.
    """
    unknown = ("unknown", "", 0)
    if provider not in SUPPORTED_PROVIDERS or not screen or len(screen) > MAX_SCREEN_CHARS:
        return unknown
    rows = chat_screen._rows(screen)
    lines = ["".join(cell.char for cell in row).rstrip() for row in rows]
    signs = [line[0] for line in lines if line.startswith((chat_screen._GLYPH[provider], "!"))]
    if signs[-1:] == ["!"]:
        return "blocked", "", 0  # shell mode, at any width: Enter would run the person's line as a command
    shown, box = chat_screen._read(provider, screen)
    if box is not None:
        kind = "empty" if shown.kind == "empty_input" else "blocked" if shown.prompt else "text"
        return kind, shown.box or "", len(box.above) + 1
    if shown.kind == "prompt" and shown.prompt != "menu":
        return "blocked", "", 0  # a named question: its choices can look like an input box
    found = _claude_box(lines) if provider == "claude-code" else _codex_box(lines)
    if found is None:
        # "esc to interrupt" alone is a working harness, not a question.
        busy = any(_BUSY.search(line) for line in lines[-3:])
        return ("blocked", "", 0) if shown.kind == "prompt" and not busy else unknown
    top, end, text = found
    if chat_screen._prompt_above(provider, lines[:top]):
        return "blocked", text, top
    cells = [rows[top][1:], *rows[top + 1:end]]
    while cells[0] and cells[0][0].char == " ":
        cells[0] = cells[0][1:]
    return ("empty" if chat_screen._only_dimmed(cells) else "text"), text, top


def is_factory_text(box: str, typed: Sequence[str]) -> bool:
    """The whole box is the standard inbox text, once or several times, or the latest texts typed into this pane.

    Spaces are not compared, on purpose: a text that differs only in them is the same message, and the two
    harnesses wrap long words at different places. Any other changed, added or missing character is a person's.
    """
    box, standard = _compact(box), _compact(INBOX_CHECK_PROMPT)
    if not box:
        return False
    return box == standard * (len(box) // len(standard)) or any(
        box == _compact("".join(typed[start:])) for start in range(len(typed)))


def pane_key(pane_id: str, pid) -> tuple | None:
    """This pane process. None when its start time cannot be read: then nothing is remembered for it."""
    stat = peer_process.read_proc_stat(pid) if type(pid) is int else None
    return None if stat is None else (pane_id, pid, stat[1])


def typed_texts(key: tuple | None) -> list[str]:
    return list(_typed.get(key, ()))


def remember_typed(key: tuple | None, text: str) -> None:
    if key is not None:
        _typed[key] = [*_typed.get(key, ()), text][-MAX_TYPED_PER_PANE:]


def unsent_wake_prompt_visible(
    provider: str, screen: str, prompt: str = INBOX_CHECK_PROMPT, typed: Sequence[str] | None = None,
) -> bool:
    """True only when the whole active input box is wake text of ours. Pure: it reads nothing else.

    ``typed`` also admits the standard inbox text and the texts remembered for the pane.
    """
    if provider not in SUPPORTED_PROVIDERS or not screen or len(screen) > MAX_SCREEN_CHARS:
        return False
    lines = _plain_lines(screen)
    # A second Enter needs the strict box shape also where the wider reader below knows one.
    found = _claude_box(lines) if provider == "claude-code" else _codex_box(lines)
    kind, text, _ = read_box(provider, screen)
    if found is None or kind != "text":
        return False
    # Counted from the top of the box, so that a long wake text cannot push the busy line out of view.
    if any(_BUSY.search(line) for line in lines[max(0, found[0] - 1 - _BUSY_LOOKBACK_LINES):]):
        return False
    if _compact(prompt) and _compact(text) == _compact(prompt):
        return True
    return typed is not None and is_factory_text(text, typed)


def read_pane(provider: str, pane_id: str) -> tuple[str, str]:
    """The kind and text of the pane's input box now. A failed capture is "unknown"."""
    if provider not in SUPPORTED_PROVIDERS:
        return "unknown", ""
    try:
        shot = _tmux(["capture-pane", "-p", "-e", "-t", pane_id])
    except (OSError, subprocess.SubprocessError):
        return "unknown", ""
    return read_box(provider, shot.stdout)[:2]


def look_before_typing(provider: str, pane_id: str, key: tuple | None) -> str:
    """"empty" or "unknown": type the wake. "enter_only": our text waits there. Anything else is refused."""
    kind, text = read_pane(provider, pane_id)
    if kind == "empty":
        _typed.pop(key, None)
    if kind in ("empty", "unknown"):
        return kind
    if kind == "text" and is_factory_text(text, typed_texts(key)):
        return "enter_only"
    raise MailWakeError("wake_input_not_clear", wake_attempted=False)


def _is_wake(provider: str, state: tuple[str, str], prompt: str, before: str, key: tuple | None) -> bool:
    kind, text = state
    if kind != "text":
        return False
    if before == "enter_only":
        return is_factory_text(text, typed_texts(key))
    # A label shows only a count. It is trusted only for a paste into a box that was empty just before.
    return _compact(text) == _compact(prompt) or (
        before == "empty" and chat_screen._is_label(provider, text, prompt))


def wait_for_text(
    provider: str, pane_id: str, prompt: str, before: str, key: tuple | None, *,
    fixed_wait: float, sleep=time.sleep, clock=time.monotonic,
) -> float:
    """Wait for the typed text, at most the limit. The end of the wait is never a reason to press Enter.

    Returns the seconds that passed since the typing.
    """
    if before == "unknown":
        sleep(fixed_wait)
        return fixed_wait
    started = clock()
    deadline = started + ENTER_WAIT_LIMIT_SECONDS
    for _ in range(round(ENTER_WAIT_LIMIT_SECONDS / ENTER_POLL_SECONDS)):
        if _is_wake(provider, read_pane(provider, pane_id), prompt, before, key):
            sleep(ENTER_SETTLE_SECONDS)
            break
        if clock() >= deadline:
            break
        sleep(ENTER_POLL_SECONDS)
    return clock() - started


def require_safe_enter(
    provider: str, pane_id: str, prompt: str, before: str, key: tuple | None, *, short_by: float, sleep=time.sleep,
) -> None:
    """The last read before the Enter. It raises when the box does not allow it.

    ``short_by`` is what the fixed wait still lacks: a send on a screen that cannot be read waits it out.
    """
    global _unrecognised_sends
    state = read_pane(provider, pane_id)
    if state[0] == "unknown" and before != "enter_only" and short_by > 0:
        sleep(short_by)
        state = read_pane(provider, pane_id)
    if state[0] == "unknown" and before != "enter_only":
        # A harness update that changes the screen must not silence every member.
        if provider in SUPPORTED_PROVIDERS:
            _unrecognised_sends += 1
            logger.warning("wake Enter on a %s screen that was not recognised (%d since start)",
                           provider, _unrecognised_sends)
        return
    if not _is_wake(provider, state, prompt, before, key):
        raise MailWakeError("wake_text_unsent")


def _tmux(arguments: list[str]):
    return subprocess.run(["tmux", *arguments], capture_output=True, text=True, timeout=5, check=True)


def submit_unsent_wake_prompt(
    session,
    *,
    pane_start: str,
    prompt: str = INBOX_CHECK_PROMPT,
    transport_guard: Callable[[], bool] | None = None,
    on_send: Callable[[], None] | None = None,
    typed: Sequence[str] | None = None,
) -> bool:
    """Press Enter once if the wake prompt is still unsent in the pane. True only if tmux confirmed the Enter.

    Nothing is sent unless the pane is the exact bound process, the guard allows it, and two captures a
    moment apart both show the exact wake text in the input box, and the identity and the guard hold once
    more right before the Enter. A failure before the send sends nothing. on_send runs directly before the send:
    once it has run, False means that the pane may or may not have got the Enter.
    """
    provider = getattr(session, "provider", None)
    if provider not in SUPPORTED_PROVIDERS:
        return False
    if not session.tmux_target or not session.pane_id or session.pid is None:
        return False

    def same_pane() -> bool:
        if peer_process.pane_is_alive(session.pid, pane_start) is not True:
            return False
        if transport_guard is not None and not transport_guard():
            return False
        lookup = _tmux(["display-message", "-p", "-t", session.pane_id, "#{pane_id}|#{pane_pid}"])
        return lookup.stdout.strip() == f"{session.pane_id}|{session.pid}"

    def prompt_unsent() -> bool:
        shot = _tmux(["capture-pane", "-p", "-e", "-t", session.pane_id])
        return unsent_wake_prompt_visible(provider, shot.stdout, prompt, typed)

    try:
        if not same_pane() or not prompt_unsent():
            return False
        time.sleep(RECHECK_DELAY_SECONDS)
        if not same_pane() or not prompt_unsent():
            return False
        # A capture can take seconds. The pane and the guard are checked again right before the Enter.
        if not same_pane():
            return False
        # The guard once more: nothing runs between this and the Enter.
        if transport_guard is not None and not transport_guard():
            return False
        if on_send is not None:
            on_send()
        _tmux(["send-keys", "-t", session.pane_id, "Enter"])
    except (OSError, subprocess.SubprocessError):
        return False
    return True


@dataclass(frozen=True)
class SentWake:
    """Captured when the wake's Enter was sent."""

    attempt_id: int
    member_id: int
    provider: str
    pane_id: str
    pane_pid: int
    pane_start: str
    prompt: str
    generation: int
    entered_at: float  # time.monotonic() directly before the wake's Enter command
    team_was_autonomous: bool = False


async def _still_wanted(db, wake: SentWake) -> bool:
    """Would this ordinary wake still be allowed now? Anything unclear answers no."""
    now = datetime.utcnow()
    member = await db.get(MailTeamMember, wake.member_id)
    if member is None:
        return False
    try:
        pane = await agent_mail_service._nudge_session_for_member(db, member.id, now)
    except MailWakeError:
        return False  # switched off, stale or ambiguous
    if (pane.pane_id, pane.pid, pane.provider) != (wake.pane_id, wake.pane_pid, wake.provider):
        return False
    if await agent_mail_service._verified_pane_start(db, pane, now) != wake.pane_start:
        return False
    unread, pending = await agent_mail_service.counts_for_member(db, member.id)
    if not (unread or pending) and not await agent_mail_service._has_pending_continuation_ack(db, member.id, now):
        return False
    if wake.team_was_autonomous:
        preset = await db.get(AgentTeamPreset, member.team_preset_id)
        if preset is None or not preset.autonomy_enabled:
            return False
    if member.team_slot_id is None:
        return True
    items = await db.scalars(select(GithubWorkItem).where(GithubWorkItem.owner_slot_id == member.team_slot_id))
    for item in items.all():
        if await db.scalar(select(blocking_observation_wait(item, now))):
            return False
    return True


async def follow_up_wake(
    wake: SentWake, *, session_factory, sleep=asyncio.sleep, clock=time.monotonic, press: bool = True,
) -> bool:
    """Press Enter once if our wake text is still in the input line, then record a text that stayed. Never types.

    ``press`` is False for a wake with its caller's own guard: it gets the last look only.
    """

    def current() -> bool:
        # A newer wake to the pane, a HOLD or the end of the window stops this one, also in its thread.
        return (agent_mail_service.wake_generation(wake.pane_id) == wake.generation and hold_code() is None
                and clock() < wake.entered_at + RESUBMIT_CUTOFF_SECONDS)

    pane = SimpleNamespace(provider=wake.provider, pane_id=wake.pane_id, pid=wake.pane_pid, tmux_target=wake.pane_id)
    key = (wake.pane_id, wake.pane_pid, wake.pane_start)

    async def press_once() -> bool:
        for due in RESUBMIT_DELAYS_SECONDS:
            # Timed from the wake's Enter: a slow check shortens the next wait and never moves the window.
            await sleep(max(0, wake.entered_at + due - clock()))
            if not current():
                return False
            async with session_factory() as db:
                if not await _still_wanted(db, wake):
                    return False
            issued = []
            if await asyncio.to_thread(
                submit_unsent_wake_prompt, pane, pane_start=wake.pane_start, prompt=wake.prompt,
                transport_guard=current, on_send=lambda: issued.append(True), typed=typed_texts(key),
            ):
                async with session_factory() as db:
                    attempt = await db.get(MailWakeAttempt, wake.attempt_id)
                    if attempt is not None:
                        attempt.resubmitted_at = datetime.utcnow()
                        await db.commit()
                return True
            if issued:
                return False  # the Enter may be in the pane although the call failed: the one attempt is used up
        return False

    pressed = False
    try:
        if press:
            pressed = await press_once()
    except Exception as exc:  # a task nobody awaits; the type only, never a screen or a prompt
        logger.warning("wake follow-up stopped: %s", type(exc).__name__)
    try:
        await sleep(max(0, wake.entered_at + RESUBMIT_CUTOFF_SECONDS - clock()))
        await _record_if_unsent(wake, key, session_factory)
    except Exception as exc:
        logger.warning("wake last look stopped: %s", type(exc).__name__)
    return pressed


async def _record_if_unsent(wake: SentWake, key: tuple, session_factory) -> None:
    """The last look. A wake whose text is still in the box is not "delivered". It sends nothing."""
    if (agent_mail_service.wake_generation(wake.pane_id) != wake.generation
            or peer_process.pane_is_alive(wake.pane_pid, wake.pane_start) is not True):
        return
    kind, text = await asyncio.to_thread(read_pane, wake.provider, wake.pane_id)
    if kind == "empty":
        _typed.pop(key, None)
    if kind != "text" or not (_compact(text) == _compact(wake.prompt) or is_factory_text(text, typed_texts(key))
                              or chat_screen._is_label(wake.provider, text, wake.prompt)):
        return
    async with session_factory() as db:
        attempt = await db.get(MailWakeAttempt, wake.attempt_id)
        if attempt is not None:
            attempt.result, attempt.failure_code = "unsent", "wake_text_unsent"
            await db.commit()
