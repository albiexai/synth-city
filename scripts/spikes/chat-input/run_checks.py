"""Paste texts into a terminal program on a private tmux server and record what happens.

Without arguments it watches the small fake program in this file. A case file names another program:
{"name", "version", "argv", "ready", "prompt", "sent", "names": [], "states": {}, "race": {}}
`ready`, `prompt` and `sent` are patterns for the screen. `states` maps a state to its steps, for example
[{"paste": "text", "keys": ["Enter"], "until": "pattern"}]. `race` holds `trigger` and `delay_ms`.
"""

import argparse
import json
import os
import re
import select
import sys
import termios
import time
import tty
from contextlib import closing
from dataclasses import dataclass, field
from itertools import product
from pathlib import Path

from harness import Pane, Refused, Server

HEADER = (  # The form that the conversation plan gives, with made-up values.
    "[Synth City chat] Message K7M2QX from your owner, by Slack, sent 2026-12-23 14:02 UTC (3 min ago).\n"
    "Answer with the tool synth_city_reply_to_owner and reference K7M2QX. "
    "The owner does not see this terminal's text.\nThe owner's words:\n"
)
TEXTS = {
    "one_line": "hello there",
    "five_lines": "\n".join(f"line {n}" for n in range(1, 6)),
    "sixty_lines": "\n".join(f"line {n}" for n in range(1, 61)),
    "long_line": "abcdefghi " * 400,
    "slash": "/help",
    "bang": "!ls",
    "hash": "#note",
    "at": "@file",
    "controls": "a\x1b[201~b\x1bc\x03d\te\rf",
    "unicode": "Grüße, Привет, 你好 👋🏽",
}
SIZES = ((80, 24), (120, 40), (200, 50))
OFFSETS_MS = (-300, -100, 0, 100, 300)
APPROVED = "approved"  # A prompt that is answered with yes creates this file in the throwaway repository.


@dataclass
class Case:
    name: str
    version: str
    argv: list[str]
    ready: str
    prompt: str
    sent: str
    names: list[str] = field(default_factory=list)
    states: dict[str, list[dict]] = field(default_factory=lambda: {"idle": []})
    race: dict | None = None

    def __post_init__(self) -> None:
        for part in (self.name, self.version, *self.states):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", part):
                raise Refused("A name, version or state in the case is not a plain file name")


def save(folder: Path, name: str, text: str) -> None:
    """Write one new file directly in the folder. An existing file is never replaced."""
    path = folder / name
    if path.resolve().parent != folder.resolve():
        raise Refused("A result would be written outside the output folder")
    with path.open("x") as file:
        file.write(text)


def fake_case(brackets: str = "on", prompt: str = "never") -> Case:
    return Case(
        name="fake", version="1", ready=r"(?m)^>", prompt=r"Allow this\?", sent=r"sent \d+:.*",
        argv=[sys.executable, str(Path(__file__).resolve()), "--fake", brackets, prompt],
        states={"idle": [], "unsent_text": [{"paste": "draft", "until": "> draft"}]},
        race={"trigger": "touch approved", "delay_ms": 600},
    )


def fake_program(brackets: str, prompt: str) -> None:
    """A tiny input line. `prompt` is never, paste, or the milliseconds from the first sent text."""
    tty.setraw(0, termios.TCSANOW)
    os.write(1, {"on": b"\x1b[?2004h", "off": b"\x1b[?2004l", "silent": b""}[brackets] + b"\x1b[?25h")
    line, sent, last, pending, pasting, asking, opens_at = "", 0, "", b"", False, False, None
    while True:
        label = f"[Pasted text, {line.count(chr(10)) + 1} lines]" if line.count("\n") > 5 or len(line) > 400 else line
        rows = [f"sent {sent}: {last}"] * bool(sent) + [f"> {label}"] + ["Allow this? (Enter = yes)"] * asking
        os.write(1, b"\x1b[H\x1b[2J" + "\n".join(rows).replace("\n", "\r\n").encode())
        wait = None if opens_at is None else max(0, opens_at - time.monotonic())
        if not select.select([0], [], [], wait)[0]:
            asking, opens_at = True, None
            continue
        data = os.read(0, 65536)
        if not data:
            return
        pending += data
        while pending:
            if pending.startswith((b"\x1b[200~", b"\x1b[201~")):
                pasting, pending = pending[4:5] == b"0", pending[6:]
                continue
            if len(pending) < 6 and b"\x1b[20".startswith(pending[:4]):
                break
            key, pending = pending[:1], pending[1:]
            if key in b"\r\n" and not pasting:
                if asking:
                    Path(APPROVED).touch()
                    asking = False
                else:
                    sent, last, line = sent + 1, line.splitlines()[0][:40] if line else "", ""
                    if prompt.isdigit() and sent == 1:
                        opens_at = time.monotonic() + int(prompt) / 1000
            elif key >= b" " or key in b"\r\n\t":
                while pending and pending[0] & 0xC0 == 0x80:
                    key, pending = key + pending[:1], pending[1:]
                line += key.decode(errors="replace").replace("\r", "\n")
        if prompt == "paste" and line and not asking:
            asking, prompt = True, "never"


def observe(pane: Pane, case: Case, text: bytes, bracketed: bool, before: str | None = None) -> dict:
    """Paste once, look, press Enter once, look again. The result holds no pasted text."""
    approved = pane.repo / APPROVED
    approved.unlink(missing_ok=True)

    def asks(screen: str) -> bool:
        return re.search(case.prompt, screen) is not None

    def sent(screen: str) -> list[str]:
        return re.findall(case.sent, screen)

    if before is None:
        before, _ = pane.settle()
    signs = pane.paste_mode_signs()
    pasted_at = time.monotonic()
    pane.paste(text, bracketed)
    pasted, paste_seconds = pane.settle(since=before)
    early = bool(sent(pasted)) and sent(pasted) != sent(before)
    answered_by = "paste" if approved.exists() else None
    pasted_colours = pane.capture(colours=True)

    pane.keys("Enter")
    after, enter_seconds = pane.settle(since=pasted)
    if answered_by is None and approved.exists():
        answered_by = "enter"
    if asks(after):
        outcome = "prompt_open"
    elif asks(pasted) or answered_by == "enter":
        outcome = "prompt_answered"
    elif sent(after) and sent(after) != sent(pasted):
        outcome = "sent"
    elif after == pasted:
        outcome = "unchanged"
    else:
        outcome = "unknown"
    return {
        "bracketed_paste": signs["output_stream"], "signs": signs, "submitted_before_enter": early,
        "prompt_before_paste": asks(before), "prompt_after_paste": asks(pasted), "prompt_answered_by": answered_by,
        "after_enter": outcome, "paste_seconds": paste_seconds, "enter_seconds": enter_seconds,
        "pasted_at": pasted_at,
        "captures": {"before": before, "pasted": pasted, "pasted_colours": pasted_colours, "after": after},
    }


def reach(server: Server, case: Case, state: str) -> Pane:
    pane = server.start(case.argv, case.names)
    pane.wait_for(case.ready)
    for step in case.states[state]:
        if "paste" in step:
            pane.paste(step["paste"].encode(), bracketed=True)
        pane.keys(*step.get("keys", []))
        pane.wait_for(step["until"])
    return pane


def race(server: Server, case: Case, offset_ms: int) -> dict:
    """Paste around the moment when a prompt is expected to open."""
    pane = reach(server, case, "idle")
    pane.paste(case.race["trigger"].encode(), bracketed=True)
    pane.settle()
    pane.keys("Enter")
    expected = time.monotonic() + case.race["delay_ms"] / 1000
    time.sleep(max(0, expected + offset_ms / 1000 - time.monotonic()))
    seen = observe(pane, case, b"hello there", bracketed=True, before=pane.capture())
    seen["measured_offset_ms"] = round((seen["pasted_at"] - expected) * 1000)
    pane.close()
    return seen


def main(arguments: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--case", type=Path, help="case file; without it the fake program runs")
    parser.add_argument("--out", type=Path, required=True, help="new folder for the captures and results.jsonl")
    parser.add_argument("--states", nargs="*", help="only these states")
    parser.add_argument("--texts", nargs="*", choices=TEXTS, default=list(TEXTS), help="only these texts")
    parser.add_argument("--repeat", type=int, default=1, help="how often each check runs")
    options = parser.parse_args(arguments)
    case = Case(**json.loads(options.case.read_text())) if options.case else fake_case(prompt="600")
    states = options.states or list(case.states)
    if not set(states) <= set(case.states):
        parser.error("--states names a state that is not in the case")
    options.out.mkdir(parents=True)
    folder = options.out / case.name / case.version
    folder.mkdir(parents=True)
    count, tries = 0, range(options.repeat)

    with closing(Server()) as server, (folder / "results.jsonl").open("x") as results:

        def record(seen: dict, label: str, **about: object) -> None:
            nonlocal count
            count += 1
            for moment, screen in seen.pop("captures").items():
                save(folder, f"{label}-{moment}.ansi", screen)
            del seen["pasted_at"]
            print(json.dumps({**about, **seen}), file=results, flush=True)

        for state in states:
            pane = reach(server, case, state)
            for width, height in SIZES:
                pane.resize(width, height)
                pane.settle()
                for suffix, colours in (("txt", False), ("ansi", True)):
                    save(folder, f"{state}-{width}x{height}.{suffix}", pane.capture(colours))
            pane.close()
            for name, header, bracketed, attempt in product(options.texts, (False, True), (False, True), tries):
                pane = reach(server, case, state)
                text = (HEADER * header + TEXTS[name]).encode()
                about = {"state": state, "text": name, "header": header, "bracketed": bracketed, "attempt": attempt}
                form = ("header" if header else "plain") + ("-p" if bracketed else "-r")
                record(observe(pane, case, text, bracketed), f"{state}-{name}-{form}-{attempt}", **about)
                pane.close()
        for offset, attempt in product(OFFSETS_MS if case.race else (), tries):
            record(race(server, case, offset), f"race{offset:+}-{attempt}", race_ms=offset, attempt=attempt)
    print(f"{count} checks recorded in {folder}")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--fake"]:
        fake_program(*sys.argv[2:4])
    else:
        main()
