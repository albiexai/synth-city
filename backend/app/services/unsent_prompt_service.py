"""Detect a wake prompt left unsent in a pane's input box, and submit it with Enter only (#1061).

A wake types the prompt into the pane and then presses Enter. Sometimes the text is typed but the Enter
does not land, so the text sits in the input box and the member never sees a wake.

``unsent_wake_prompt_visible`` is a pure check of a captured screen. It reads only the active input box at
the bottom, never the scrollback, and it answers True only when the text in the box is exactly the wake
prompt. A partial text, the prompt plus other text, an empty box, a placeholder, a paste placeholder or the
prompt only in scrollback all answer False: a false negative costs nothing, an Enter on something else does.

``submit_unsent_wake_prompt`` sends one Enter after the same identity checks the wake transport makes, and
never types text.

``follow_up_wake`` runs it after an ordinary wake that sent its Enter (#2725). Before each press it reads again,
in a new database session, that the wake is still wanted: the same pane is still the member's wake target, there
is still unread or pending Mail, and nothing pauses or holds the factory. It sends at most one Enter, and only
within 15 seconds of the wake's own. A wake that came with its caller's own guard gets no follow-up, because
that guard cannot be asked again later.

Limits, point in time: the checks verify the pane's identity, not what is happening in it. The text can change
between the last capture and the Enter. A paste placeholder is not recognized.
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
from typing import Callable

from sqlalchemy import select

from app.models.database import AgentTeamPreset, GithubWorkItem, MailTeamMember, MailWakeAttempt
from app.services.agent_mail_service import INBOX_CHECK_PROMPT, MailWakeError, agent_mail_service
from app.services.github_coordination_service import hold_code
from app.services.owner_observation_pause import blocking_observation_wait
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


def _claude_box(lines: list[str]) -> tuple[int, str] | None:
    """The Claude Code input box, between the last two rule lines: its first line and its text after the glyph."""
    rules = [index for index, line in enumerate(lines) if _RULE.match(line.strip())]
    if len(rules) < 2:
        return None
    top, bottom = rules[-2], rules[-1]
    if len(lines) - 1 - bottom > _CLAUDE_STATUS_LINES:
        return None  # the last rules are in the scrollback, not around the active box
    box = lines[top + 1:bottom]
    if not box or not box[0].startswith("❯"):
        return None
    return top, " ".join([box[0][1:]] + [line.strip() for line in box[1:]])


def _codex_box(lines: list[str]) -> tuple[int, str] | None:
    """The Codex input box, the last prompt line and its indented continuation lines: first line and text."""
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
    between_rules = (  # for a box on the first line, lines[start - 1] is the last line, which is never a rule
        _RULE.match(lines[start - 1]) and len(tail) in (2, 3) and _RULE.match(tail[0])
        and _CODEX_FOOTER.match(tail[1]) and all(_CODEX_WARNING.match(line) for line in tail[2:])
    )
    if not (blank_then_footer or between_rules):
        return None
    return start, " ".join([lines[start][1:]] + [line.strip() for line in lines[start + 1:end]])


def unsent_wake_prompt_visible(provider: str, screen: str, prompt: str = INBOX_CHECK_PROMPT) -> bool:
    """True only when the active input box holds exactly the wake prompt. Pure: it reads nothing else."""
    if provider not in SUPPORTED_PROVIDERS or not screen or len(screen) > MAX_SCREEN_CHARS:
        return False
    lines = _plain_lines(screen)
    box = _claude_box(lines) if provider == "claude-code" else _codex_box(lines)
    if box is None:
        return False
    top, text = box
    # Counted from the top of the box, so that a long wake text cannot push the busy line out of view.
    if any(_BUSY.search(line) for line in lines[max(0, top - _BUSY_LOOKBACK_LINES):]):
        return False
    return bool(_collapse(prompt)) and _collapse(text) == _collapse(prompt)


def _tmux(arguments: list[str]):
    return subprocess.run(["tmux", *arguments], capture_output=True, text=True, timeout=5, check=True)


def submit_unsent_wake_prompt(
    session,
    *,
    pane_start: str,
    prompt: str = INBOX_CHECK_PROMPT,
    transport_guard: Callable[[], bool] | None = None,
    on_send: Callable[[], None] | None = None,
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
        shot = _tmux(["capture-pane", "-p", "-t", session.pane_id])
        return unsent_wake_prompt_visible(provider, shot.stdout, prompt)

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


async def follow_up_wake(wake: SentWake, *, session_factory, sleep=asyncio.sleep, clock=time.monotonic) -> bool:
    """Press Enter once if exactly this wake's text is still in the input line. Never types text."""

    def current() -> bool:
        # A newer wake to the pane, a HOLD or the end of the window stops this one, also in its thread.
        return (agent_mail_service.wake_generation(wake.pane_id) == wake.generation and hold_code() is None
                and clock() < wake.entered_at + RESUBMIT_CUTOFF_SECONDS)

    pane = SimpleNamespace(provider=wake.provider, pane_id=wake.pane_id, pid=wake.pane_pid, tmux_target=wake.pane_id)
    try:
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
                transport_guard=current, on_send=lambda: issued.append(True),
            ):
                async with session_factory() as db:
                    attempt = await db.get(MailWakeAttempt, wake.attempt_id)
                    if attempt is not None:
                        attempt.resubmitted_at = datetime.utcnow()
                        await db.commit()
                return True
            if issued:
                return False  # the Enter may be in the pane although the call failed: the one attempt is used up
    except Exception as exc:  # a task nobody awaits; the type only, never a screen or a prompt
        logger.warning("wake follow-up stopped: %s", type(exc).__name__)
    return False
