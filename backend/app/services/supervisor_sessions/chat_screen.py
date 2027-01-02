"""Say when a chat message can be typed into a Supervisor's terminal (CV-R3, #2744).

Pure functions over one captured screen, taken with ``tmux capture-pane -p -e``. Without ``-e`` a dimmed
suggestion looks like typed text. An empty input line needs positive proof. Every other screen is
``unknown``, ``unsent_text`` or ``prompt``, and chat waits.

The caller must check two things that the text cannot show: ``#{pane_in_mode}`` (tmux copy mode, which looks
like an empty line) and ``#{pane_dead}`` (the program ended).

The patterns come from docs/superpowers/spikes/2026-12-24-supervisor-chat-input.md. They were measured with
``MEASURED_VERSIONS``. For another version, capture its screens and run the tests over them first.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Literal, NamedTuple

ScreenKind = Literal["empty_input", "unsent_text", "prompt", "unknown"]

MEASURED_VERSIONS = {"claude-code": "2.1.357", "codex-cli": "0.180.0"}
CHAT_HARNESSES: frozenset[str] = frozenset(MEASURED_VERSIONS)
# The largest screen must fit, as for a viewer (``pane_hub.SUBSCRIBER_BYTES``): at 200 by 60, with other colours and
# styles in each cell, tmux gave 933,925 bytes (#3673). A screen above this stays unknown.
MAX_SCREEN_CHARS = 1024 * 1024


@dataclass(frozen=True)
class ChatScreen:
    kind: ScreenKind
    # question, permission, plan, trust, sign_in, model_picker, resume_picker, update_notice, model_notice,
    # notice, menu. A menu can also be open over unsent text.
    prompt: str | None = None
    # The text of the input line on one line. It is chat text: not in the repr, so not in a log.
    box: str | None = field(default=None, repr=False)


class _Cell(NamedTuple):
    char: str
    dim: bool
    inverse: bool


_Row = list[_Cell]


class _Box(NamedTuple):
    rows: list[_Row]  # without the glyph and the indent
    width: int
    above: list[str]
    status_lines: int


_GLYPH = {"claude-code": "❯", "codex-cli": "›"}
_ESCAPE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[([0-?]*)[ -/]*([@-~])")
# A narrower terminal is not measured. It breaks the line that is the only sign of an open prompt into two rows.
MIN_WIDTH = 80
_RULE = re.compile(rf"─{{{MIN_WIDTH},}}")
_MAX_STATUS_LINES = 3
# Codex wraps ``model · folder · title``. With a long folder path the status area has four rows, never more (#3555).
# Each part has its own colour, and every row must continue it. tmux ends a colour at the row's end or in the next row.
_COLOUR, _END, _PART = r"\x1b\[38;[0-9;]+m", r"\x1b\[39m", r"[^\x1b\n]"
_CODEX_STATUS = re.compile(
    rf"(?:{_END})?  {_COLOUR}{_PART}+{_END} · (?P<folder>{_COLOUR})[~/]{_PART}*(?:{_END}\n  (?P=folder){_PART}+)*"
    rf"(?:{_END}(?: |\n  )·(?: |\n  )(?P<title>{_COLOUR}){_PART}+(?:{_END}\n  (?P=title){_PART}+)*)?(?:{_END})?"
)
_CODEX_HINT = re.compile(
    r"  tab to queue message|  (?:← for agents · \? for shortcuts)?(?: +⚠ \d{1,3} warnings? · f2 to view)?")

# A prompt that replaces the input line has a line with its keys at the bottom.
_KEYS = re.compile(r"\b(?:enter|esc)\b|^\s*ctrl\+g to edit", re.IGNORECASE)
_KEY_LINES = 3
_SIGNS = {
    "claude-code": (
        ("trust", r"Trust this (?:folder|repository)\?"),
        ("sign_in", r"Select login method|Choose the text style|Paste code here"),
        ("model_picker", r"^\s*Select model"),
        ("resume_picker", r"^\s*Resume session"),
        ("plan", r"Would you like to proceed\?|Ready to code\?"),
        ("permission", r"Do you want to (?:proceed|create|make this edit|overwrite)"),
        ("question", r"enter to (?:select|submit)\b"),
    ),
    "codex-cli": (
        ("trust", r"Trust this folder\?"),
        ("sign_in", r"Sign in with ChatGPT"),
        ("model_picker", r"^\s*Select (?:Model|Reasoning)"),
        ("resume_picker", r"^\s*Resume a previous session"),
        ("update_notice", r"Update available ·"),
        ("model_notice", r"Try new model"),
        ("plan", r"Implement this plan\?"),
        ("permission", r"Would you like to (?:run the following command|make the following edits)\?"),
        ("question", r"enter to submit answer"),
    ),
}
# Signs of a prompt that stays open above an active input line.
_OPEN_ABOVE = re.compile(
    r"^\s*[❯›]?\s*1\. Yes\b|Send or clear your message to answer|It shows once you send or clear"
    r"|Waiting for permission…|\besc to cancel\b"
)
# The harness's own output starts with this. A prompt above it is history. A user's message ("❯") is no
# proof: it can be a queued one, below a prompt that is still open.
_LATER_OUTPUT = {"claude-code": "●", "codex-cli": "•"}
_CODEX_NOTICE = re.compile(r"enter select · esc dismiss")
_CODEX_MENU = re.compile(r"^ {2}enter")

_CLAUDE_LABEL_BREAKS, _CLAUDE_LABEL_CHARS = 3, 800
_CODEX_LABEL_CHARS = 1000
_TALL_MIN_CHARS = 40


def _rows(screen: str) -> list[_Row]:
    """The screen as cells. tmux carries colours over to the next line, so this does too."""
    rows, row, dim, inverse, position = [], [], False, False, 0
    while position < len(screen):
        escape = _ESCAPE.match(screen, position)
        if escape:
            position = escape.end()
            if escape[2] == "m":
                dim, inverse = _style(escape[1], dim, inverse)
            continue
        char = screen[position]
        position += 1
        if char == "\n":
            rows.append(row)
            row = []
        elif char == "\xa0":
            row.append(_Cell(" ", dim, inverse))
        elif ord(char) >= 32:
            row.append(_Cell(char, dim, inverse))
    rows.append(row)
    for row in rows:
        while row and row[-1].char == " ":
            row.pop()
    while rows and not rows[-1]:
        rows.pop()
    return rows


def _style(parameters: str, dim: bool, inverse: bool) -> tuple[bool, bool]:
    codes = parameters.split(";")
    while codes:
        code = codes.pop(0)
        if code in ("38", "48", "58"):  # a colour: its numbers are not styles
            del codes[: 2 if codes[:1] == ["5"] else 4]
        elif code in ("", "0"):
            dim = inverse = False
        elif code in ("2", "22"):
            dim = code == "2"
        elif code in ("7", "27"):
            inverse = code == "7"
    return dim, inverse


def _plain(row: _Row) -> str:
    return "".join(cell.char for cell in row)


def _find_box(provider: str, rows: list[_Row], max_status: int = _MAX_STATUS_LINES) -> _Box | None:
    """The active input line: between the last two rules, with only status lines below."""
    lines = [_plain(row) for row in rows]
    rules = [index for index, line in enumerate(lines) if _RULE.fullmatch(line)]
    if len(rules) < 2 or lines[rules[-2]] != lines[rules[-1]]:
        return None
    top, bottom = rules[-2:]
    status, box = lines[bottom + 1:], lines[top + 1:bottom]
    if len(status) > max_status or any(not line.startswith("  ") for line in status):
        return None
    if not box or not box[0].startswith((_GLYPH[provider], "!")) or box[0][1:2] not in ("", " "):
        return None
    if any(line and not line.startswith("  ") for line in box[1:]):
        return None
    return _Box([row[2:] for row in rows[top + 1:bottom]], len(lines[top]), lines[:top], len(status))


def _four_status_rows(screen: str, rows: list[_Row]) -> bool:
    """The last four rows are the whole status area of Codex, and nothing else."""
    last = len(rows)
    status = [row.rstrip() for row in screen.split("\n")[max(0, last - 4):last]]
    if rows and _CODEX_HINT.fullmatch(_plain(rows[-1])):
        status.pop()
    return bool(_CODEX_STATUS.fullmatch("\n".join(status).replace("\n\x1b[39m", "\x1b[39m\n")))


def _only_dimmed(rows: list[_Row]) -> bool:
    """No typed text. The block cursor is one inverse cell and can stand on the first dimmed letter."""
    cells = [cell for row in rows for cell in row]
    if len(cells) > 1 and cells[0].inverse and cells[1].dim:
        cells = cells[1:]
    return all(cell.dim or cell.char == " " for cell in cells)


def _prompt_above(provider: str, above: list[str]) -> str | None:
    """A prompt that is open while the input line is active."""
    shown = [line for line in above if line.strip()]
    if provider == "codex-cli" and any(_CODEX_NOTICE.search(line) for line in shown[-_KEY_LINES:]):
        return "notice"
    for index in range(len(shown) - 1, -1, -1):
        if _OPEN_ABOVE.search(shown[index]):
            return _named_prompt(provider, shown[: index + 1])
        if shown[index].startswith(_LATER_OUTPUT[provider]):
            return None
    return None


def _named_prompt(provider: str, lines: list[str]) -> str:
    """The kind of the prompt: the nearest sign from the bottom."""
    for line in reversed(lines):
        for name, sign in _SIGNS[provider]:
            if re.search(sign, line):
                return name
    return "menu"


def _read(
    provider: str, screen: str, pasted: str | None = None, *, chat: bool = False,
) -> tuple[ChatScreen, _Box | None]:
    """``pasted``: the whole text that was just pasted into a proven empty line. Only this can prove a full line.

    ``chat``: also know four status rows of Codex. The Agent Mail wake reads without it.
    """
    unknown = ChatScreen("unknown"), None
    if provider not in CHAT_HARNESSES or len(screen) > MAX_SCREEN_CHARS:
        return unknown
    rows = _rows(screen)
    four = chat and provider == "codex-cli" and _four_status_rows(screen, rows)
    box = _find_box(provider, rows, 4 if four else _MAX_STATUS_LINES)
    if box is None:
        lines = [line for line in map(_plain, rows) if line]
        if any(_KEYS.search(line) for line in lines[-_KEY_LINES:]):
            return ChatScreen("prompt", _named_prompt(provider, lines)), None
        return unknown
    text = " ".join(" ".join(map(_plain, box.rows)).split())
    prompt = _prompt_above(provider, box.above)
    if prompt:
        return ChatScreen("prompt", prompt, text), box
    shell_mode = _plain(rows[len(box.above) + 1]).startswith("!")
    if not shell_mode and _only_dimmed(box.rows):
        return (ChatScreen("empty_input", box=""), box) if box.status_lines else unknown
    if not box.status_lines and not _is_tall(provider, box) and not _is_full(provider, screen, box, pasted):
        return unknown  # the screen is cut
    menu = provider == "codex-cli" and bool(box.above) and _CODEX_MENU.match(box.above[-1])
    # In shell mode Enter runs the text as a command, so the line never holds a message.
    return ChatScreen("unsent_text", "menu" if menu else None, text), None if shell_mode else box


def read_chat_screen(provider: str, screen: str) -> ChatScreen:
    """What the screen shows. The caller also checks ``pane_in_mode`` and ``pane_dead``."""
    return _read(provider, screen, chat=True)[0]


def box_holds(provider: str, screen: str, text: str, *, line_was_empty: bool = False, same_size: bool = False) -> bool:
    """True when the screen has an active input line, no prompt anywhere, and shows exactly this text or
    exactly this harness's label for it.

    A label shows only a count, and a tall text in Codex shows only its end. Both match only with
    ``line_was_empty``: the caller read ``empty_input`` directly before it pasted this text. A text
    that fills the line of Codex exactly also needs ``same_size``: no look since then had another terminal size.
    """
    text = text.replace("\xa0", " ")
    shown, box = _read(provider, screen, text if line_was_empty and same_size else None, chat=True)
    if shown.kind != "unsent_text" or shown.prompt or box is None or not text.strip():
        return False
    rows = [_plain(row) for row in box.rows]
    if _shows(rows, text, box.width):
        return True
    if not line_was_empty:
        return False
    if _is_label(provider, shown.box or "", text):
        return True
    return _is_tall(provider, box) and _shows_end([_plain(box.rows[0][:-1]).rstrip(), *rows[1:]], text, box.width)


def sent_after_enter(
    provider: str, before: str, after: str, text: str, *, line_was_empty: bool = False, same_size: bool = False,
) -> bool:
    """True only when the line held this text before the Enter and is a proven empty line after it.

    An unchanged screen is False. Claude Code can show the old line for 65 ms, so read again. After a False
    never press Enter again: it can answer a prompt.
    """
    return box_holds(provider, before, text, line_was_empty=line_was_empty, same_size=same_size) and (
        read_chat_screen(provider, after).kind == "empty_input"
    )


def _is_label(provider: str, shown: str, text: str) -> bool:
    if provider == "codex-cli":
        return len(text) > _CODEX_LABEL_CHARS and shown == f"[Pasted Content {len(text)} chars]"
    breaks = text.count("\n")
    if breaks < _CLAUDE_LABEL_BREAKS and len(text) <= _CLAUDE_LABEL_CHARS:
        return False
    count = rf" \+{breaks} lines" if breaks else ""
    return re.fullmatch(rf"\[Pasted text #\d+{count}\]", shown) is not None


def _is_tall(provider: str, box: _Box) -> bool:
    """Codex scrolls a tall text in the line. A dimmed arrow then ends the first visible row."""
    first = box.rows[0]
    return provider == "codex-cli" and len(first) > 1 and first[-1].char == "↑" and first[-1].dim


def _is_full(provider: str, screen: str, box: _Box, pasted: str | None) -> bool:
    """A text that fills the line of Codex exactly hides the status lines, and nothing scrolls, so no arrow is there.

    A terminal that just got smaller can look the same until Codex draws again. The proof is the whole text, the lower
    rule in the last row, and the height that Codex gives a full line: two thirds of the terminal, rounded down, with
    both rules. Measured at 14 heights from 15 to 60 rows, such as 24 -> 14 rows of text, 30 -> 18, 40 -> 24, 60 -> 38.
    """
    if provider != "codex-cli" or pasted is None:
        return False
    last = len(screen.removesuffix("\n").split("\n"))  # with the empty rows at the end, which ``_rows`` drops
    height = len(box.rows) + 2
    return len(box.above) + height == last and height == last * 2 // 3 and _shows(
        [_plain(row) for row in box.rows], pasted, box.width)


def _shows_end(rows: list[str], text: str, width: int) -> bool:
    if len("".join(rows)) <= _TALL_MIN_CHARS or not rows[0]:
        return False
    start = text.find(rows[0], 1)
    while start > 0:
        if _shows(rows, text[start:], width):
            return True
        start = text.find(rows[0], start + 1)
    return False


def _shows(rows: list[str], text: str, width: int) -> bool:
    """Exactly this text, row by row. A new row needs a line break in the text, or a word that did not fit."""
    rest = text.rstrip()
    rows = [row.rstrip() for row in rows]
    while rows and not rows[-1]:
        rows.pop()
    for index, row in enumerate(rows):
        if index:
            line_break = re.match(r" *\n", rest)
            if line_break:
                rest = rest[line_break.end():]
            else:
                rest, row = rest.lstrip(" "), row.lstrip(" ")
                word = re.match(r"\S*", rest)[0]
                if _width(rows[index - 1]) + 1 + _width(word) < width - 4:
                    return False
        if not rest.startswith(row):
            return False
        rest = rest[len(row):]
    return not rest


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)
