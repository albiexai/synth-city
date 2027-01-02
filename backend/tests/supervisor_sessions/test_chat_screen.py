"""The chat classifier, over the screens that CV-X1b captured from the real harnesses (CV-R3, #2744)."""
import json
import re
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import unsent_prompt_service
from app.services.supervisor_sessions.tmux import PaneProbe
from app.services.supervisor_sessions.chat_screen import (
    MAX_SCREEN_CHARS, MEASURED_VERSIONS, box_holds, read_chat_screen, sent_after_enter,
)

ROOT = Path(__file__).parents[1] / "fixtures" / "chat_screens"
TEXTS = json.loads((ROOT / "texts.json").read_text(encoding="utf-8"))
CAPTURES = {
    (provider, name): entry
    for provider, version in MEASURED_VERSIONS.items()
    for name, entry in json.loads((ROOT / provider / version / "index.json").read_text(encoding="utf-8")).items()
}
PROMPTS = {
    "tool_permission": "permission", "edit_permission": "permission", "plan_approval": "plan",
    "recap_notice": "notice", "working": "permission", "idle": "menu",
}
# The line does not show the pasted text: a menu took it over, it is shell mode, or it was not cleaned.
NOT_HELD = {
    ("claude-code", "idle-bang-plain-pasted"), ("claude-code", "idle-controls-header-pasted"),
    ("codex-cli", "idle-bang-plain-pasted"), ("codex-cli", "idle-controls-header-pasted"),
    ("codex-cli", "idle-controls-plain-pasted"), ("codex-cli", "idle-at-header-pasted"),
    ("codex-cli", "idle-at-plain-pasted"), ("codex-cli", "popup-idle-end_at_dot"),
    ("codex-cli", "popup-idle-end_dollar"),
}
BOTH = pytest.mark.parametrize("provider", ["claude-code", "codex-cli"])
GLYPH = {"claude-code": "❯\xa0", "codex-cli": "› "}


def screen(provider: str, name: str) -> str:
    return (ROOT / provider / MEASURED_VERSIONS[provider] / f"{name}.ansi").read_bytes().decode()


def text_of(entry: dict) -> str:
    return (TEXTS["header"] if entry.get("header") else "") + TEXTS["texts"][entry["text"]]


HELLO = TEXTS["header"] + TEXTS["texts"]["one_line"]


def lines_of(provider: str, name: str) -> list[str]:
    return screen(provider, name).rstrip("\n").split("\n")


def rules(lines: list[str]) -> list[int]:
    return [i for i, line in enumerate(lines) if re.search(r"(^|m)─{20,}", line)][-2:]


def in_width(shown: str, width: int) -> str:
    """A simulation of a narrower terminal, without colours. No real terminal below 80 columns was captured."""
    plain = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]", "", shown)
    return "\n".join(part for line in plain.rstrip("\n").split("\n") for part in (
        ["─" * width] if re.fullmatch("─{20,}", line) else textwrap.wrap(line, width, subsequent_indent="  ") or [""]))


def above_line(provider: str, name: str, added: list[str]) -> str:
    """The capture with more lines directly above its input line."""
    lines = lines_of(provider, name)
    top = rules(lines)[0]
    return "\n".join(lines[:top] + ["\x1b[0m" + added[0], *added[1:]] + lines[top:])


def with_art(shown: str, more: str = "") -> str:
    """200 by 60: the input line of a capture below 56 rows of blocks. Each cell has two colours of its own (#3673)."""
    lines = shown.rstrip("\n").split("\n")
    foot = lines[rules(lines)[0]:]
    art = ["".join(f"\x1b[38;2;{100 + row};{100 + column % 150};200m\x1b[48;2;200;{100 + row};{100 + column % 150}m{more}▀"
                   for column in range(200)) + "\x1b[0m" for row in range(60 - len(foot))]
    return "\n".join(art + foot)


@BOTH
@pytest.mark.parametrize(("more", "least"), [("", 400_000), ("\x1b[1;2;3;4;5;9m" * 3 + "\x1b[29m", 933_925)],
                         ids=["two colours", "the largest that was measured"])
def test_large_colourful_screen_is_read(provider, more, least):
    """With other styles in each cell, tmux gave 933,925 bytes at 200 by 60 (#3673)."""
    shown = with_art(screen(provider, "idle-200x50"), more)
    assert least <= len(shown) <= MAX_SCREEN_CHARS
    assert read_chat_screen(provider, shown).kind == "empty_input"
    lines = shown.split("\n")
    top = rules(lines)[0]
    asked = "\n".join([*lines[:top], " esc to cancel", *lines[top:]])
    assert read_chat_screen(provider, asked).kind == "prompt"


@BOTH
def test_screen_above_the_limit_is_unknown(provider):
    shown = screen(provider, "idle-200x50")
    # Spaces at the end of a row change no cell, so only the length differs.
    longest = shown.replace("\n", " " * (MAX_SCREEN_CHARS - len(shown)) + "\n", 1)
    assert len(longest) == MAX_SCREEN_CHARS
    assert read_chat_screen(provider, longest).kind == "empty_input"
    assert read_chat_screen(provider, longest + " ").kind == "unknown"


@pytest.mark.parametrize(("provider", "name"), CAPTURES)
def test_every_capture(provider, name):
    entry, shown = CAPTURES[provider, name], screen(provider, name)
    result = read_chat_screen(provider, shown)
    # What the screen alone can show. Copy mode is not in it, and a Codex line that is exactly full looks cut.
    want = entry.get("text_shows", entry["want"])
    assert result.kind == want
    if want == "prompt" and entry["state"] != "plan_approval" and name != "idle-slash-plain-after":
        assert result.prompt == PROMPTS.get(entry["state"], entry["state"])
    if entry.get("moment") == "pasted":
        held = "unsent_text" in (want, entry["want"]) and (provider, name) not in NOT_HELD
        assert box_holds(provider, shown, text_of(entry), line_was_empty=True, same_size=True) is held


@pytest.mark.parametrize("question", ["Trust this folder?", "Trust this repository?"])
def test_claude_trust_question_texts(question):
    # The captured title has ANSI colour changes between its words.
    shown = screen("claude-code", "trust-80x24").replace("folder?", question.removeprefix("Trust this "))
    assert question in re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", shown)
    assert read_chat_screen("claude-code", shown).prompt == "trust"


@pytest.mark.parametrize("state,usable", [("0:0", True), ("1:0", False), ("0:1", False), ("", False)])
def test_setup_capture_requires_a_live_pane_outside_copy_mode(monkeypatch, state, usable):
    shown = screen("claude-code", "idle-80x24")
    probe = PaneProbe()
    monkeypatch.setattr(probe, "_run", lambda *args: SimpleNamespace(returncode=0, stdout=f"{state}\n{shown}"))
    assert probe.capture_chat("%42") == (shown if usable else None)


@BOTH
def test_unknown_screen_is_never_empty(provider):
    lines = lines_of(provider, "idle-80x24")
    top, bottom = rules(lines)
    variants = {
        "nothing": "",
        "other program": "user@host:~$ ",
        "too long": screen(provider, "idle-80x24") + " " * MAX_SCREEN_CHARS,
        "other glyph": "\n".join(lines).replace(GLYPH[provider][0], ">"),
        "narrower than any measured terminal": "\n".join(lines).replace("─" * 80, "─" * 79),
        "rules of different length": "\n".join(lines[:top] + [lines[top] + "─"] + lines[top + 1:]),
        "text below that is not a status line": "\n".join([*lines, "user@host:~$ "]),
        "too many lines below": "\n".join([*lines, "  a", "  b", "  c"]),
        "box without a status line": "\n".join(lines[:bottom + 1]),
        "line in the box without its indent": "\n".join(lines[:bottom] + ["\x1b[0mx"] + lines[bottom:]),
    }
    assert {name: read_chat_screen(provider, shown).kind for name, shown in variants.items()} == dict.fromkeys(
        variants, "unknown"
    )
    assert read_chat_screen("gemini-cli", "\n".join(lines)).kind == "unknown"
    # Text that is not dimmed was typed. 38;5;2 is a colour: the 2 in it does not mean dimmed.
    for code in ("0", "0;38;5;2", "0;38;2;2;2;2", "0;2;22"):
        typed = re.sub(r"\x1b\[(0;)?2m", f"\x1b[{code}m", "\n".join(lines))
        assert typed != "\n".join(lines) and read_chat_screen(provider, typed).kind == "unsent_text"


@BOTH
def test_prompt_in_scrollback_is_not_active(provider):
    marker = {"claude-code": "● Done.", "codex-cli": "• Done."}[provider]
    old = [" Do you want to proceed?", " 1. Yes", "  2. No", " esc to cancel", ""]
    assert read_chat_screen(provider, above_line(provider, "idle-80x24", [*old, marker, ""])).kind == "empty_input"
    # Without later output of the harness, the same lines are an open prompt. A queued message is no output.
    for below in ([], ["❯ a queued message", ""]):
        assert read_chat_screen(provider, above_line(provider, "idle-80x24", old + below)).kind == "prompt"


@BOTH
def test_box_with_extra_text_does_not_match(provider):
    shown = screen(provider, "unsent_multiline-80x24")
    draft = "draft one\ndraft two\ndraft three"
    assert box_holds(provider, shown, draft) and box_holds(provider, shown, draft + " ")
    for other in (
        "draft one\ndraft two", "draft two\ndraft three", draft + " more", "draft one draft two draft three",
        "draft one\n\ndraft two\ndraft three", "draft onedraft two\ndraft three", "draft  one\ndraft two\ndraft three", "",
    ):
        assert not box_holds(provider, shown, other, line_was_empty=True), other
    # Shell mode: Enter runs the line as a command.
    shell = screen(provider, "idle-bang-plain-pasted")
    assert read_chat_screen(provider, shell).box == "ls" and not box_holds(provider, shell, "ls")


def test_label_with_wrong_count_does_not_match():
    claude, codex = screen("claude-code", "idle-one_line-header-pasted"), screen("codex-cli", "label_limit-chars_1001-pasted")
    assert box_holds("claude-code", claude, "a\nb\nc\nd", line_was_empty=True)
    assert box_holds("codex-cli", codex, "é" * 1001, line_was_empty=True)
    for text in ("a\nb\nc", "a\nb\nc\nd\ne", "a"):
        assert not box_holds("claude-code", claude, text, line_was_empty=True)
    for count in (1000, 1002):
        assert not box_holds("codex-cli", codex, "é" * count, line_was_empty=True)
    # A text that is too short for a label does not match one.
    assert not box_holds("codex-cli", codex.replace("1001 chars", "1000 chars"), "é" * 1000, line_was_empty=True)
    one = screen("claude-code", "label_limit-chars_801-pasted")
    assert box_holds("claude-code", one, "w" * 801, line_was_empty=True)
    assert not box_holds("claude-code", one, "w" * 800, line_was_empty=True)


@pytest.mark.parametrize(("provider", "name"), [
    ("claude-code", "idle-one_line-header-pasted"), ("codex-cli", "label_limit-chars_1001-pasted"),
    ("codex-cli", "idle-sixty_lines-plain-pasted"),
])
def test_label_or_cut_text_needs_a_line_that_was_empty(provider, name):
    before, text = screen(provider, name), text_of(CAPTURES[provider, name])
    after = screen(provider, "idle-120x40")
    assert box_holds(provider, before, text, line_was_empty=True)
    assert sent_after_enter(provider, before, after, text, line_was_empty=True)
    assert not box_holds(provider, before, text)
    assert not sent_after_enter(provider, before, after, text)


def test_end_of_a_tall_codex_text():
    shown, text = screen("codex-cli", "idle-sixty_lines-plain-pasted"), TEXTS["texts"]["sixty_lines"]
    lines = shown.rstrip("\n").split("\n")
    top, bottom = rules(lines)
    short = "\n".join([*lines[: top + 4], *lines[bottom:]])
    for other, held in ((shown, text), (short, text[: text.index("\nline 40")])):
        assert box_holds("codex-cli", other, held, line_was_empty=True) is (other is shown)
    # An arrow that is not dimmed was typed.
    assert read_chat_screen("codex-cli", re.sub(r"\x1b\[2m↑", "↑", shown)).kind == "unknown"


FULL = {f"fill-{size}-{count}-pasted": count for size, count in (
    ("80x24", 14), ("80x30", 18), ("120x24", 14), ("120x40", 24))}


@pytest.mark.parametrize("name", FULL)
def test_full_codex_line_needs_the_whole_text_down_to_the_last_row(name):
    """A text that fills the line exactly hides the status lines, and no arrow is there. The screen looks cut."""
    shown, text = screen("codex-cli", name), TEXTS["texts"][f"rows_{FULL[name]}"]
    assert box_holds("codex-cli", shown, text, line_was_empty=True, same_size=True)
    assert not box_holds("codex-cli", shown, text, line_was_empty=True)
    assert not box_holds("codex-cli", shown, text, same_size=True)
    lines = shown.removesuffix("\n").split("\n")
    top, bottom = rules(lines)
    assert bottom == len(lines) - 1  # the lower rule is the last row of the terminal
    refused = {
        "changed letter": shown.replace("row 7 of", "row 7 oF"),
        "missing last row": "\n".join([*lines[:bottom - 1], lines[bottom]]),
        "missing row": "\n".join([*lines[:top + 2], *lines[top + 3:]]),
        "typed text at the end": "\n".join([*lines[:bottom - 1], lines[bottom - 1] + " and more", lines[bottom]]),
        "a typed row": "\n".join([*lines[:bottom], "  and more", lines[bottom]]),
        "empty row below": shown + "\n",
        "no lower rule": "\n".join(lines[:bottom]),
        "open prompt above": "\n".join([*lines[:top], " esc to cancel", *lines[top:]]),
        "open menu above": "\n".join([*lines[:top], "  enter select", *lines[top:]]),
        "shell mode": shown.replace("›", "!"),
    }
    for case, other in refused.items():
        assert other != shown and not box_holds("codex-cli", other, text, line_was_empty=True, same_size=True), case
    # One row of text less or more, whole and exact, at the same height of the terminal: a cut screen.
    less = [*lines[:bottom - 1], lines[bottom]], text.rsplit("\n", 1)[0]
    more = [*lines[:bottom], "  one more row", lines[bottom]], text + "\none more row"
    for rows, words in (less, more):
        held = {height: box_holds("codex-cli", "\n".join(([""] * 9 + rows)[-height:]), words, line_was_empty=True,
                                  same_size=True) for height in range(len(lines) - 2, len(lines) + 3)}
        assert not held[len(lines)] and any(held.values()), held  # in a terminal of its own height it is full
    for other in (text + " and more", text[:-1], text[text.index("\n") + 1:], "x" * 1001):
        assert not box_holds("codex-cli", shown, other, line_was_empty=True, same_size=True), other


@BOTH
def test_text_in_a_cut_screen_stays_unknown(provider):
    """A terminal that got smaller cuts the status lines. The box does not have the height of a full line."""
    lines, draft = lines_of(provider, "unsent_multiline-80x24"), "draft one\ndraft two\ndraft three"
    cut = "\n".join(lines[:rules(lines)[1] + 1])
    for shown in (cut, cut + "\n\n"):
        assert read_chat_screen(provider, shown).kind == "unknown"
        assert not box_holds(provider, shown, draft, line_was_empty=True, same_size=True)


@pytest.mark.parametrize("name", [
    "path75-title-idle", "path230-start-idle", "path230-start-pasted", "path230-title-idle", "path230-title-pasted"])
def test_four_status_rows_of_codex_need_the_whole_pattern(name):
    """A long folder path. Each row must continue the coloured model, folder and title of Codex."""
    shown = screen("codex-cli", f"status-80x24-{name}")
    lines = shown.rstrip("\n").split("\n")
    (top, bottom), kind = rules(lines), read_chat_screen("codex-cli", shown).kind
    head, status = lines[:bottom + 1], lines[bottom + 1:]
    assert len(status) == 4 and kind == ("empty_input" if name.endswith("idle") else "unsent_text")
    others = ["  model output", "\x1b[39m  1. Yes, continue", "› 1. Yes", "", "  \x1b[38;5;1mcoloured output\x1b[39m",
              "  \x1b[1mtab\x1b[0m to change the answer"]
    wrong = [[*status[:row], other, *status[row + 1:]] for row in range(4) for other in others if row < 3 or other]
    wrong += [[*status, status[-1]], [*status, "  x"], [status[0].replace("~", "folder"), *status[1:]], status[::-1]]
    for rows in wrong:
        assert read_chat_screen("codex-cli", "\n".join([*head, *rows])).kind == "unknown", rows
    assert read_chat_screen("codex-cli", "\n".join([" esc to cancel", *lines[top:]])).kind == "prompt"
    claude = lines_of("claude-code", "idle-80x24")
    assert read_chat_screen("claude-code", "\n".join([*claude[:rules(claude)[1] + 1], *status])).kind == "unknown"
    assert unsent_prompt_service.read_box("codex-cli", shown)[0] == "unknown"  # the Mail wake does not change


def test_matching_label_under_a_prompt_does_not_match():
    names = [name for provider, name in CAPTURES if provider == "claude-code" and (
        name.startswith("prompt-over-pasted-text") or name == "plan_approval-one_line-header-pasted")]
    assert len(names) == 7
    for name in names:
        shown = screen("claude-code", name)
        assert "[Pasted text #1 +3 lines]" in shown
        assert not box_holds("claude-code", shown, HELLO, line_was_empty=True)
    # The slash menu can cover the sign. The option above the line is then the only one.
    shown = screen("claude-code", "prompt-over-pasted-text-lead100")
    covered = re.sub(r"Send or clear your message[^\x1b]*", "/add-dir  Add a working directory", shown)
    assert covered != shown and read_chat_screen("claude-code", covered).kind == "prompt"


def test_plan_prompt_in_a_narrow_terminal_is_not_missed():
    """The only sign of this prompt is one long line. In a narrow terminal it takes two rows."""
    shown = screen("claude-code", "plan_approval-one_line-header-pasted")
    for width in range(20, 120):
        narrow = in_width(shown, width)
        assert read_chat_screen("claude-code", narrow).kind == ("unknown" if width < 80 else "prompt"), width
        assert not box_holds("claude-code", narrow, HELLO, line_was_empty=True), width


@pytest.mark.parametrize("sign", ["Send or clear your message to answer", "esc to cancel"])
def test_one_sign_left_of_a_prompt_is_enough(sign):
    """A low terminal can cut off the top of a prompt. Both screens are made from real captures."""
    if sign == "esc to cancel":  # no capture has this line above an active input line
        shown = above_line("claude-code", "idle-one_line-header-pasted", [" tab to amend · esc to cancel", ""])
    else:
        lines = lines_of("claude-code", "edit_permission-one_line-header-pasted")
        shown = "\n".join(lines[next(i for i, line in enumerate(lines) if "1. Yes" in line) + 1:])
    assert sign in shown and "1. Yes" not in shown
    assert read_chat_screen("claude-code", shown).kind == "prompt"
    assert not box_holds("claude-code", shown, HELLO, line_was_empty=True)


@BOTH
def test_unchanged_screen_after_enter_is_not_sent(provider):
    before = screen(provider, "idle-one_line-header-pasted")
    prompt, empty = screen(provider, "tool_permission-120x40"), screen(provider, "idle-120x40")
    assert sent_after_enter(provider, before, empty, HELLO, line_was_empty=True)
    for after in (before, prompt, ""):
        assert not sent_after_enter(provider, before, after, HELLO, line_was_empty=True)
    # An empty line is no sign when the line did not hold this text before.
    for held in (empty, prompt, screen(provider, "unsent_text-120x40")):
        assert not sent_after_enter(provider, held, empty, HELLO, line_was_empty=True)


@pytest.mark.parametrize("state", ["idle", "working"])
def test_late_redraw_after_enter(state):
    still, sent = (screen("claude-code", f"{state}-late_redraw-{part}") for part in ("1-still-there", "2-sent"))
    assert not sent_after_enter("claude-code", still, still, HELLO, line_was_empty=True)
    assert sent_after_enter("claude-code", still, sent, HELLO, line_was_empty=True)


@BOTH
def test_cut_screen_is_unknown(provider):
    lines = lines_of(provider, "idle-80x24")
    for end in range(rules(lines)[1] + 2):
        assert read_chat_screen(provider, "\n".join(lines[:end])).kind == "unknown"
    lines = lines_of(provider, "unsent_text-80x24")
    assert read_chat_screen(provider, "\n".join(lines[:rules(lines)[1] + 1])).kind == "unknown"
    lines = lines_of(provider, "tool_permission-80x24")
    for end in range(len(lines)):
        assert read_chat_screen(provider, "\n".join(lines[:end])).kind in ("unknown", "prompt")


@BOTH
def test_text_that_looks_like_an_empty_box_in_output(provider):
    lines = lines_of(provider, "idle-80x24")
    box = lines[rules(lines)[0]:]
    assert read_chat_screen(provider, "\n".join(box)).kind == "empty_input"
    prompt = screen(provider, "tool_permission-80x24")
    assert read_chat_screen(provider, "\n".join([*box, prompt])).kind == "prompt"
    assert read_chat_screen(provider, "\n".join([*box, "\x1b[0m", "  some output", "  more output"])).kind == "unknown"
    # Harnesses indent the output of tools and of the model.
    assert read_chat_screen(provider, "\n".join("  " + line for line in box)).kind == "unknown"
