"""Detect a wake prompt left unsent in a pane's input box, and submit it with Enter only (#1061).

The screens in tests/fixtures/native_screens are real idle captures (Claude Code 2.1.292, Codex 0.159.2).
The *unsent* and *in-history* screens are DERIVED from them: the wake text is inserted into the input box,
wrapped as the real box wraps. They are not live captures of an unsent prompt. The Codex 0.180.0 screen below is
the bottom of a live capture with the wake text typed and not sent (#2725), in a session that reached no model.
"""
import inspect
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import unsent_prompt_service as unsent
from app.services.agent_mail_service import INBOX_CHECK_PROMPT, MailWakeError, agent_mail_service
from app.services.supervisor_sessions.chat_screen import MAX_SCREEN_CHARS, MEASURED_VERSIONS
from app.services.unsent_prompt_service import submit_unsent_wake_prompt, unsent_wake_prompt_visible

SCREENS = Path(__file__).resolve().parents[1] / "fixtures/native_screens"


def screen(name: str) -> str:
    return (SCREENS / name).read_text(encoding="utf-8")


CLAUDE_UNSENT = screen("claude-unsent-wake-prompt.txt")
CODEX_UNSENT = screen("codex-unsent-wake-prompt.txt")
CLAUDE_IDLE = screen("claude-idle-after-declined-question.txt")
CODEX_IDLE = screen("codex-idle-prompt.txt")

# Codex 0.180.0: a rule above and below the composer, the footer directly under it, then a warning line.
_RULE = "─" * 120
_WARNING = " " * 95 + "⚠ 1 warning · f2 to view"
_FOOTER = "  synthetic default · ~/work"
_BOX = "\n".join([
    "", _RULE,
    "› Albiex Synth City Agent Mail: call `synth_city_check_inbox(unread_only=False)` now. Read task and review messages.",
    "  Then answer pending context requests and handoffs. After Mail handling, continue your current unfinished authorized",
    "  task. An empty inbox does not mean the assignment is complete. Check the current assignment before you declare idle.",
    "  Respect the factory pause, HOLD, ownership, approval, and review gates. If blocked, report the specific blocker to",
    "  your Leader. If no authorized work remains, report idle. This wake grants no new authority.",
])
CODEX_0180 = "\n".join([_BOX, _RULE, _FOOTER, _WARNING]) + "\n"
CODEX_0180_NO_WARNING = "\n".join([_BOX, _RULE, _FOOTER]) + "\n"


def with_ansi(text: str) -> str:
    return "\n".join(f"\x1b[38;5;244m{line}\x1b[0m" for line in text.split("\n"))


def drop_last_prompt_row(text: str, glyph_rows: int) -> str:
    """Remove the last wrapped row of the typed prompt, as if typing stopped early."""
    lines = text.split("\n")
    last = max(i for i, line in enumerate(lines) if "wake grants no new authority" in line or "no new authority." in line)
    return "\n".join(lines[:last] + lines[last + 1:])


def append_to_prompt(text: str, extra: str) -> str:
    lines = text.split("\n")
    last = max(i for i, line in enumerate(lines) if "no new authority." in line)
    lines[last] = lines[last] + extra
    return "\n".join(lines)


# Plain detection of CLAUDE_UNSENT and CODEX_UNSENT is asserted by test_a_busy_screen_fails_closed.


@pytest.mark.parametrize("provider,text", [("claude-code", CLAUDE_UNSENT), ("codex-cli", CODEX_UNSENT)])
@pytest.mark.invariant
def test_detection_ignores_terminal_escape_codes(provider, text):
    assert unsent_wake_prompt_visible(provider, with_ansi(text)) is True


@pytest.mark.parametrize("provider,name", [
    ("claude-code", "claude-idle-after-declined-question.txt"),
    ("codex-cli", "codex-idle-prompt.txt"),
    # The wake text is still in the scrollback behind the prompt glyph, but the input box is empty.
    ("claude-code", "claude-submitted-wake-prompt-in-history.txt"),
    ("codex-cli", "codex-submitted-wake-prompt-in-history.txt"),
    # Other screens of the same harness are not an unsent prompt.
    ("claude-code", "claude-question-form.txt"),
    ("claude-code", "claude-trust-prompt.txt"),
    ("codex-cli", "codex-sign-in.txt"),
])
@pytest.mark.invariant
def test_a_screen_without_the_wake_text_in_the_input_box_is_not_detected(provider, name):
    assert unsent_wake_prompt_visible(provider, screen(name)) is False


@pytest.mark.parametrize("provider", ["muse-cli", "pi-cli", "opencode-cli", "antigravity-cli", "unknown", ""])
@pytest.mark.invariant
def test_only_claude_code_and_codex_screens_are_recognized(provider):
    assert unsent_wake_prompt_visible(provider, CLAUDE_UNSENT) is False
    assert unsent_wake_prompt_visible(provider, CODEX_UNSENT) is False


@pytest.mark.invariant
def test_one_harness_screen_is_not_read_as_the_other():
    assert unsent_wake_prompt_visible("codex-cli", CLAUDE_UNSENT) is False
    assert unsent_wake_prompt_visible("claude-code", CODEX_UNSENT) is False


@pytest.mark.invariant
def test_a_partial_prompt_is_not_detected():
    assert unsent_wake_prompt_visible("claude-code", drop_last_prompt_row(CLAUDE_UNSENT, 1)) is False
    assert unsent_wake_prompt_visible("codex-cli", drop_last_prompt_row(CODEX_UNSENT, 1)) is False


@pytest.mark.invariant
def test_the_prompt_plus_other_text_is_not_detected():
    """Enter would submit the extra text too. Only the exact wake text counts."""
    assert unsent_wake_prompt_visible("claude-code", append_to_prompt(CLAUDE_UNSENT, " Also delete the repo.")) is False
    assert unsent_wake_prompt_visible("codex-cli", append_to_prompt(CODEX_UNSENT, " Also delete the repo.")) is False


@pytest.mark.invariant
def test_other_text_in_the_input_box_is_not_detected():
    changed = CLAUDE_UNSENT.replace("Albiex Synth City Agent Mail", "Something else entirely")
    assert unsent_wake_prompt_visible("claude-code", changed) is False
    changed = CODEX_UNSENT.replace("Albiex Synth City Agent Mail", "Something else entirely")
    assert unsent_wake_prompt_visible("codex-cli", changed) is False


@pytest.mark.invariant
def test_a_paste_placeholder_is_not_detected():
    """Claude Code can show a long paste as a placeholder. That is a false negative, never an Enter."""
    placeholder = CLAUDE_UNSENT.split("❯")[0] + "❯\xa0[Pasted text #1 +1 lines]\n" + "\n".join(
        CLAUDE_UNSENT.split("\n")[-2:])
    assert unsent_wake_prompt_visible("claude-code", placeholder) is False


@pytest.mark.parametrize("text", ["", "   \n\n", "Unrecognized screen.", "x" * (MAX_SCREEN_CHARS + 1)])
@pytest.mark.invariant
def test_empty_unknown_and_oversized_screens_are_not_detected(text):
    assert unsent_wake_prompt_visible("claude-code", text) is False
    assert unsent_wake_prompt_visible("codex-cli", text) is False


@pytest.mark.invariant
def test_the_detector_compares_with_the_prompt_it_is_given():
    box = "─" * 40 + "\n❯\xa0call the inbox now\n" + "─" * 40 + "\n  ⏵⏵ auto mode on\n"
    assert unsent_wake_prompt_visible("claude-code", box, "call the inbox now") is True
    assert unsent_wake_prompt_visible("claude-code", box) is False


# ---- the Enter-only helper -------------------------------------------------

SESSION = SimpleNamespace(provider="claude-code", pane_id="%8", pid=41000, tmux_target="team:0.0")


class FakePane:
    def __init__(self, monkeypatch, screens):
        self.calls, self.screens = [], list(screens)
        self.identity, self.alive = "%8|41000", True
        self.after_capture, self.captures = {}, 0
        monkeypatch.setattr(unsent.subprocess, "run", self.run)
        monkeypatch.setattr(unsent.peer_process, "pane_is_alive", lambda pid, start: self.alive)
        monkeypatch.setattr(unsent.time, "sleep", lambda seconds: None)

    def run(self, args, **options):
        self.calls.append(list(args))
        if args[1] == "display-message":
            return SimpleNamespace(returncode=0, stdout=self.identity + "\n")
        if args[1] == "capture-pane":
            if isinstance(self.screens[0], Exception):
                raise self.screens.pop(0)
            shown = self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
            self.captures += 1
            if self.captures in self.after_capture:
                self.after_capture[self.captures]()  # the pane changes while the capture runs
            return SimpleNamespace(returncode=0, stdout=shown)
        return SimpleNamespace(returncode=0, stdout="")

    @property
    def keys(self):
        return [call for call in self.calls if call[1] == "send-keys"]


def never_typed_text(pane):
    return all("-l" not in call for call in pane.calls)


@pytest.mark.parametrize("provider,text", [
    ("claude-code", CLAUDE_UNSENT), ("codex-cli", CODEX_UNSENT), ("codex-cli", CODEX_0180),
    ("codex-cli", CODEX_0180_NO_WARNING), ("codex-cli", CODEX_0180.replace("1 warning ·", "3 warnings ·")),
], ids=["claude", "codex", "codex-0180", "codex-0180-no-warning", "codex-0180-two-or-more-warnings"])
@pytest.mark.invariant
def test_an_unsent_prompt_gets_exactly_one_enter_and_no_text(monkeypatch, provider, text):
    pane = FakePane(monkeypatch, [text, text])
    session = SimpleNamespace(**{**vars(SESSION), "provider": provider})

    assert submit_unsent_wake_prompt(session, pane_start="27") is True

    assert pane.keys == [["tmux", "send-keys", "-t", "%8", "Enter"]]
    assert never_typed_text(pane)


@pytest.mark.invariant
def test_the_identity_is_checked_before_each_capture_and_before_the_enter(monkeypatch):
    pane = FakePane(monkeypatch, [CLAUDE_UNSENT, CLAUDE_UNSENT])

    submit_unsent_wake_prompt(SESSION, pane_start="27")

    assert [call[1] for call in pane.calls] == [
        "display-message", "capture-pane", "display-message", "capture-pane", "display-message", "send-keys"]


@pytest.mark.parametrize("provider,idle", [("claude-code", CLAUDE_IDLE), ("codex-cli", CODEX_IDLE)])
@pytest.mark.invariant
def test_an_empty_input_box_gets_no_enter(monkeypatch, provider, idle):
    pane = FakePane(monkeypatch, [idle])
    session = SimpleNamespace(**{**vars(SESSION), "provider": provider})

    assert submit_unsent_wake_prompt(session, pane_start="27") is False

    assert pane.keys == []


@pytest.mark.invariant
def test_a_different_pane_gets_no_enter(monkeypatch):
    pane = FakePane(monkeypatch, [CLAUDE_UNSENT, CLAUDE_UNSENT])
    pane.identity = "%9|41000"

    assert submit_unsent_wake_prompt(SESSION, pane_start="27") is False
    assert pane.keys == []


@pytest.mark.parametrize("provider,text", [("claude-code", CLAUDE_UNSENT), ("codex-cli", CODEX_0180)],
                         ids=["claude", "codex-0180"])
@pytest.mark.invariant
def test_a_new_process_in_the_pane_gets_no_enter(monkeypatch, provider, text):
    pane = FakePane(monkeypatch, [text, text])
    pane.identity = "%8|52000"
    session = SimpleNamespace(**{**vars(SESSION), "provider": provider})

    assert submit_unsent_wake_prompt(session, pane_start="27") is False
    assert pane.keys == []


@pytest.mark.invariant
def test_a_dead_pane_gets_no_enter(monkeypatch):
    pane = FakePane(monkeypatch, [CLAUDE_UNSENT, CLAUDE_UNSENT])
    pane.alive = False

    assert submit_unsent_wake_prompt(SESSION, pane_start="27") is False
    assert pane.keys == []


@pytest.mark.invariant
def test_a_transport_guard_that_says_stop_gets_no_enter(monkeypatch):
    pane = FakePane(monkeypatch, [CLAUDE_UNSENT, CLAUDE_UNSENT])

    assert submit_unsent_wake_prompt(SESSION, pane_start="27", transport_guard=lambda: False) is False
    assert pane.keys == []


@pytest.mark.invariant
def test_text_that_vanishes_before_the_enter_gets_no_enter(monkeypatch):
    pane = FakePane(monkeypatch, [CLAUDE_UNSENT, CLAUDE_IDLE])

    assert submit_unsent_wake_prompt(SESSION, pane_start="27") is False
    assert pane.keys == []


@pytest.mark.invariant
def test_text_that_changes_before_the_enter_gets_no_enter(monkeypatch):
    pane = FakePane(monkeypatch, [CLAUDE_UNSENT, append_to_prompt(CLAUDE_UNSENT, " Also delete the repo.")])

    assert submit_unsent_wake_prompt(SESSION, pane_start="27") is False
    assert pane.keys == []


@pytest.mark.parametrize("provider", ["muse-cli", "pi-cli", "opencode-cli", "unknown"])
@pytest.mark.invariant
def test_an_unsupported_provider_is_not_touched(monkeypatch, provider):
    pane = FakePane(monkeypatch, [CLAUDE_UNSENT])
    session = SimpleNamespace(**{**vars(SESSION), "provider": provider})

    assert submit_unsent_wake_prompt(session, pane_start="27") is False
    assert pane.calls == []


@pytest.mark.parametrize("missing", ["pane_id", "pid", "tmux_target"])
@pytest.mark.invariant
def test_an_unbound_session_is_not_touched(monkeypatch, missing):
    pane = FakePane(monkeypatch, [CLAUDE_UNSENT])
    session = SimpleNamespace(**{**vars(SESSION), missing: None})

    assert submit_unsent_wake_prompt(session, pane_start="27") is False
    assert pane.calls == []


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("tmux", 5), OSError("no tmux")])
@pytest.mark.invariant
def test_a_tmux_failure_gets_no_enter(monkeypatch, error):
    pane = FakePane(monkeypatch, [error])

    assert submit_unsent_wake_prompt(SESSION, pane_start="27") is False
    assert pane.keys == []


@pytest.mark.invariant
def test_the_module_never_types_text():
    """The only key it may send is Enter. A literal-text send would type the prompt again."""
    source = inspect.getsource(unsent)
    assert '"-l"' not in source and "'-l'" not in source
    assert source.count('"Enter"') == 1


@pytest.mark.parametrize("provider,text", [("claude-code", CLAUDE_UNSENT), ("codex-cli", CODEX_UNSENT)])
@pytest.mark.invariant
def test_an_input_box_that_has_scrolled_up_is_not_the_active_box(provider, text):
    """Lots of output below it means the box is scrollback, not the input line the member would send."""
    scrolled = text.rstrip("\n") + "\n" + "\n".join(f"output line {n}" for n in range(12)) + "\n"
    assert unsent_wake_prompt_visible(provider, scrolled) is False


# ---- review 5939012062 on 146a06ab -------------------------------------------


@pytest.mark.invariant
def test_a_pane_process_that_changes_during_the_second_capture_gets_no_enter(monkeypatch):
    pane = FakePane(monkeypatch, [CLAUDE_UNSENT, CLAUDE_UNSENT])
    pane.after_capture[2] = lambda: setattr(pane, "identity", "%8|52000")

    assert submit_unsent_wake_prompt(SESSION, pane_start="27") is False
    assert pane.keys == []


@pytest.mark.invariant
def test_a_pane_that_dies_during_the_second_capture_gets_no_enter(monkeypatch):
    pane = FakePane(monkeypatch, [CLAUDE_UNSENT, CLAUDE_UNSENT])
    pane.after_capture[2] = lambda: setattr(pane, "alive", False)

    assert submit_unsent_wake_prompt(SESSION, pane_start="27") is False
    assert pane.keys == []


@pytest.mark.invariant
def test_a_transport_guard_withdrawn_during_the_second_capture_gets_no_enter(monkeypatch):
    pane = FakePane(monkeypatch, [CLAUDE_UNSENT, CLAUDE_UNSENT])
    asked = []

    def guard():
        asked.append(1)
        return len(asked) < 3  # allowed before each capture, withdrawn after the second one

    assert submit_unsent_wake_prompt(SESSION, pane_start="27", transport_guard=guard) is False
    assert len(asked) == 3
    assert pane.keys == []


def codex_history_without_composer() -> str:
    """V1's counterexample: the submitted prompt, the response and the elapsed-time line, no composer."""
    lines = screen("codex-submitted-wake-prompt-in-history.txt").split("\n")
    cut = next(i for i, line in enumerate(lines) if line.startswith("› Ask Codex"))
    return "\n".join(lines[:cut]).rstrip("\n") + "\n"


@pytest.mark.invariant
def test_a_codex_screen_without_an_active_composer_is_not_detected():
    assert unsent_wake_prompt_visible("codex-cli", codex_history_without_composer()) is False


@pytest.mark.parametrize("name,screen_text", [
    ("no footer", "\n".join(CODEX_UNSENT.split("\n")[:-2]) + "\n"),
    ("extra line after the footer", CODEX_UNSENT.rstrip("\n") + "\n  one more status line\n"),
    ("output after the box", CODEX_UNSENT.replace("\n\n  GPT-6-Astra", "\n\n• Working\n\n  GPT-6-Astra")),
    ("a footer that is not a status line", CODEX_UNSENT.replace("  GPT-6-Astra high · /home/…  ⚠ 1 warning · f2 to view", "just some text")),
    ("no blank line before the footer", CODEX_UNSENT.replace("\n\n  GPT-6-Astra", "\n  GPT-6-Astra")),
    ("0.180: output after the warning", CODEX_0180 + "• Ran a command\n"),
    ("0.180: composer in the scrollback", CODEX_0180 + "\n• Done.\n\n" + _FOOTER + "\n"),
    ("0.180: unknown line after the footer", CODEX_0180_NO_WARNING + "  press enter to confirm\n"),
    ("0.180: warning with other words", CODEX_0180.replace("f2 to view", "enter to allow")),
    ("0.180: warning not right of the footer", CODEX_0180.replace(_WARNING, _WARNING.strip())),
    ("0.180: two warning lines", CODEX_0180 + _WARNING + "\n"),
    ("0.180: warning before the footer", "\n".join([_BOX, _RULE, _WARNING, _FOOTER]) + "\n"),
    ("0.180: no footer", "\n".join([_BOX, _RULE, _WARNING]) + "\n"),
    ("0.180: output where the rule below is", CODEX_0180.replace("authority.\n" + _RULE, "authority.\n• Done.")),
    ("0.180: no rule above", CODEX_0180.replace(_RULE + "\n›", "›")),
    ("0.180: a line between the rule and the composer", CODEX_0180.replace(_RULE + "\n›", _RULE + "\n  menu\n›")),
    ("0.180: other text", CODEX_0180.replace("Albiex Synth City Agent Mail", "Something else entirely")),
], ids=["no-footer", "extra-line-after-footer", "output-after-box", "footer-not-a-status-line", "no-blank-before-footer",
        "0180-output-after", "0180-scrollback", "0180-unknown-line", "0180-other-warning", "0180-warning-at-the-left",
        "0180-two-warnings", "0180-warning-first", "0180-no-footer", "0180-no-rule-below", "0180-no-rule-above",
        "0180-line-above", "0180-other-text"])
@pytest.mark.invariant
def test_an_incomplete_or_unknown_codex_screen_fails_closed(name, screen_text):
    assert screen_text not in (CODEX_UNSENT, CODEX_0180, CODEX_0180_NO_WARNING)
    assert unsent_wake_prompt_visible("codex-cli", screen_text) is False


@pytest.mark.invariant
def test_a_claude_box_with_a_long_tail_is_not_the_active_box():
    tail = "\n".join(f"  line {n}" for n in range(4))
    assert unsent_wake_prompt_visible("claude-code", CLAUDE_UNSENT.rstrip("\n") + "\n" + tail + "\n") is False


@pytest.mark.parametrize("provider,text,marker", [
    pytest.param("claude-code", CLAUDE_UNSENT, "✻ Thinking… (esc to interrupt)", id="claude-thinking"),
    pytest.param("claude-code", CLAUDE_UNSENT, "· Working (12s · Esc to interrupt)", id="claude-working-capital-esc"),
    pytest.param("codex-cli", CODEX_UNSENT, "• Working (3s • esc to interrupt)", id="codex-working"),
])
@pytest.mark.invariant
def test_a_busy_screen_fails_closed(provider, text, marker):
    lines = text.split("\n")
    box = max(i for i, line in enumerate(lines) if line.startswith(("❯", "›")))
    top = box - 1 if provider == "claude-code" else box
    busy = "\n".join(lines[:top] + [marker] + lines[top:])

    assert unsent_wake_prompt_visible(provider, text) is True
    assert unsent_wake_prompt_visible(provider, busy) is False


_LONG_ROWS = [f"row {n} of a long wake text" for n in range(20)]


@pytest.mark.parametrize("provider,lines", [
    ("claude-code", [_RULE, "❯ " + _LONG_ROWS[0], *("  " + row for row in _LONG_ROWS[1:]), _RULE, "  ? for shortcuts"]),
    ("codex-cli", [_RULE, "› " + _LONG_ROWS[0], *("  " + row for row in _LONG_ROWS[1:]), _RULE, _FOOTER, _WARNING]),
], ids=["claude", "codex-0180"])
@pytest.mark.invariant
def test_a_long_wake_text_does_not_hide_the_busy_line(provider, lines):
    prompt = " ".join(_LONG_ROWS)
    idle = "\n".join(lines)

    assert unsent_wake_prompt_visible(provider, idle, prompt) is True
    assert unsent_wake_prompt_visible(provider, "• Working (3s • esc to interrupt)\n\n" + idle, prompt) is False


@pytest.mark.parametrize("provider,text", [
    pytest.param("claude-code", CLAUDE_UNSENT, id="claude"), pytest.param("codex-cli", CODEX_UNSENT, id="codex")])
@pytest.mark.invariant
def test_an_old_busy_line_far_up_the_scrollback_does_not_block_detection(provider, text):
    old = "✻ Thinking… (esc to interrupt)\n" + "\n".join(f"history {n}" for n in range(30)) + "\n"
    assert unsent_wake_prompt_visible(provider, old + text) is True


def _claude(box: str) -> str:
    return f"{'─' * 120}\n❯ {box}\n{'─' * 120}\n  ? for shortcuts\n"


def _codex(box: str) -> str:
    return f"{_RULE}\n› {box}\n{_RULE}\n{_FOOTER}\n{_WARNING}\n"


@pytest.mark.parametrize("provider,build", [("claude-code", _claude), ("codex-cli", _codex)])
@pytest.mark.invariant
def test_an_early_enter_leaves_an_empty_last_line_and_the_box_is_still_read(provider, build):
    """#3502: the early Enter adds a line. One wake text, two of them, and a person's text."""
    wake, mine = unsent.INBOX_CHECK_PROMPT, "a note of my own"
    assert unsent_wake_prompt_visible(provider, build(f"{wake}\n  ")) is True
    assert unsent_wake_prompt_visible(provider, build(f"{wake}\n  {wake}\n  "), typed=()) is True
    for text in (f"{mine}\n  ", f"{wake}\n  {mine}\n  ", f"{wake}\n\n  {mine}"):
        assert unsent_wake_prompt_visible(provider, build(text), typed=()) is False


@pytest.mark.parametrize("provider,build,sign", [("claude-code", _claude, "❯ "), ("codex-cli", _codex, "› ")])
@pytest.mark.invariant
def test_a_shell_line_is_never_typed_into(provider, build, sign):
    """In shell mode "!" takes the place of the sign and Enter runs the line. Also narrow, and with no footer."""
    for shell in ("! rm -r build", "!"):
        screen = build("x").replace(f"{sign}x", shell).replace("─" * 120, "─" * 60)
        for shown in (screen, f"{shell}\n\n  a footer that is not known\n"):
            assert unsent.read_box(provider, shown)[0] == "blocked"
    # A "!" line of the history above the live box is not the input line.
    assert unsent.read_box(provider, "! ls\n" + build(""))[0] == "empty"


@pytest.mark.parametrize("provider,build", [("claude-code", _claude), ("codex-cli", _codex)])
@pytest.mark.invariant
def test_a_wrap_inside_a_word_is_still_our_wake(provider, build):
    """Spaces are not compared, on purpose: the harnesses wrap long words at different places."""
    wake = unsent.INBOX_CHECK_PROMPT
    cut = wake.index("inbox") + 2  # the display breaks the row inside a word
    assert unsent_wake_prompt_visible(provider, build(f"{wake[:cut]}\n  {wake[cut:]}"), typed=()) is True
    for other in (wake.replace("inbox", "inboy"), wake.replace("inbox", "inbo"), wake.replace("inbox", "inboxs")):
        assert unsent_wake_prompt_visible(provider, build(other), typed=()) is False


MEASURED = Path(__file__).resolve().parents[1] / "fixtures/chat_screens"


@pytest.mark.parametrize("name,kind", [
    ("idle-120x40", "empty"), ("working-120x40", "empty"), ("unsent_text-120x40", "text"),
    ("question-120x40", "blocked"), ("trust-120x40", "blocked"), ("idle-bang-plain-pasted", "blocked"),
])
@pytest.mark.parametrize("provider,version", [("claude-code", "2.1.357"), ("codex-cli", "0.180.0")])
@pytest.mark.invariant
def test_the_box_of_a_measured_screen(provider, version, name, kind):
    """A dimmed hint is an empty box, also while the member works. An open question is never typed into."""
    path = MEASURED / provider / version / f"{name}.ansi"
    if not path.exists():
        pytest.skip("this harness has no such screen")
    assert unsent.read_box(provider, path.read_text(encoding="utf-8"))[0] == kind


# ---- a screen of many colours (#3746) --------------------------------------

def colourful(shown: str) -> str:
    """The capture below 56 rows of blocks, each cell with two colours of its own: about 370,000 characters."""
    row = "".join(f"\x1b[38;2;{column};9;9m\x1b[48;2;9;9;{column}m▀" for column in range(200))
    return (row + "\x1b[0m\n") * 56 + shown


def styled_idle(provider: str) -> str:
    """A capture with its styles: an empty input line, with a dimmed hint on Codex."""
    version = SCREENS.parent / "chat_screens" / provider / MEASURED_VERSIONS[provider]
    return (version / "idle-200x50.ansi").read_bytes().decode()


def busy(shown: str) -> str:
    lines = shown.split("\n")
    box = max(i for i, line in enumerate(lines) if re.match(r"(\x1b\[[0-9;]*m)*[❯›]", line))
    return "\n".join(lines[:box - 1] + ["• Working (3s • esc to interrupt)"] + lines[box - 1:])


BOTH_HARNESSES = pytest.mark.parametrize("provider,waiting", [
    ("claude-code", CLAUDE_UNSENT), ("codex-cli", CODEX_UNSENT)], ids=["claude", "codex"])


@BOTH_HARNESSES
@pytest.mark.invariant
def test_a_colourful_screen_is_read_as_the_plain_one(monkeypatch, provider, waiting):
    idle = styled_idle(provider)
    own = append_to_prompt(waiting, " and my own words")
    pane = FakePane(monkeypatch, [colourful(idle)])
    assert unsent.look_before_typing(provider, "%8", None) == "empty"

    pane.screens = [colourful(own)]
    with pytest.raises(MailWakeError, match="wake_input_not_clear"):
        unsent.look_before_typing(provider, "%8", None)
    with pytest.raises(MailWakeError, match="wake_text_unsent"):
        unsent.require_safe_enter(provider, "%8", INBOX_CHECK_PROMPT, "empty", None, short_by=0)

    assert unsent_wake_prompt_visible(provider, colourful(waiting)) is True
    assert unsent_wake_prompt_visible(provider, colourful(busy(waiting))) is False
    for shown in (idle, own, busy(idle), busy(waiting)):
        assert unsent.read_box(provider, colourful(shown))[:2] == unsent.read_box(provider, shown)[:2]
    assert unsent.read_box(provider, colourful(own) + " " * MAX_SCREEN_CHARS)[0] == "unknown"
    assert unsent_wake_prompt_visible(provider, colourful(waiting) + " " * MAX_SCREEN_CHARS) is False


class NoAttempt:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *error):
        pass

    async def get(self, *key):
        return None


@pytest.mark.parametrize("read_seconds,enters", [(1, 1), (16, 0)], ids=["in time", "past the cutoff"])
@BOTH_HARNESSES
@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_large_read_that_crosses_the_cutoff_gets_no_enter(
    monkeypatch, provider, waiting, read_seconds, enters,
):
    now = [0.0]
    pane = FakePane(monkeypatch, [colourful(waiting)])
    pane.after_capture[2] = lambda: now.__setitem__(0, now[0] + read_seconds)  # the last read before the Enter

    async def wanted(db, wake):
        return True

    async def nothing(*args):
        pass

    async def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(unsent, "_still_wanted", wanted)
    monkeypatch.setattr(unsent, "_record_if_unsent", nothing)
    monkeypatch.setattr(unsent, "hold_code", lambda: None)
    wake = unsent.SentWake(1, 1, provider, "%8", 41000, "27", INBOX_CHECK_PROMPT,
                           agent_mail_service.wake_generation("%8"), entered_at=0.0)

    pressed = await unsent.follow_up_wake(wake, session_factory=NoAttempt, sleep=sleep, clock=lambda: now[0])

    assert pane.captures == 2
    assert (pressed, len(pane.keys)) == (bool(enters), enters)
