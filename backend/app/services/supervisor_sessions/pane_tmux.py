"""Send input to one bound Supervisor pane on the managed tmux server."""

import asyncio
import re
import secrets
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from typing import Protocol

from .pane_input import ALLOWED_KEYS, InputItem, coalesce_text
from .tmux import supervisor_tmux_command

_PANE_ID = re.compile(r"%[0-9]+")
_REFUSAL = "S5_BOUND_PANE_REFUSED"
_COMMAND_TIMEOUT = 5
# Control characters except the newline: C0, DEL and C1. Half a surrogate pair cannot be sent.
_NOT_IN_CHAT = re.compile("[\x00-\x09\x0b-\x1f\x7f-\x9f\ud800-\udfff]")


@dataclass(frozen=True)
class BoundPane:
    session_id: int
    pane_id: str
    pane_pid: int

    def __post_init__(self) -> None:
        if (type(self.session_id) is not int or self.session_id < 1
                or not _PANE_ID.fullmatch(self.pane_id)
                or type(self.pane_pid) is not int or self.pane_pid < 1):
            raise ValueError("Invalid Supervisor pane binding")


class PaneTmux(Protocol):
    async def run(self, *args: str, stdin: bytes | None = None) -> tuple[int, bytes]: ...


class SupervisorTmux:
    async def run(self, *args: str, stdin: bytes | None = None) -> tuple[int, bytes]:
        command = await asyncio.to_thread(supervisor_tmux_command)  # it can read the layout file
        process = await asyncio.create_subprocess_exec(
            *command,
            *args,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(stdin), timeout=_COMMAND_TIMEOUT)
        except (TimeoutError, asyncio.CancelledError):
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
            await process.wait()
            raise
        return process.returncode, output


class PaneInputRefused(Exception):
    """The bound pane no longer accepts this input."""


class BracketedPasteOff(PaneInputRefused):
    """The pane takes input, but nothing shows that its program reads a paste as one block. tmux before 3.7 cannot tell."""

    def __init__(self, tmux_version: str) -> None:
        super().__init__("Supervisor pane shows no bracketed paste")
        self.tmux_version = tmux_version


async def _write_to_pane(tmux: PaneTmux, pane: BoundPane, command: str, *, bracketed: bool = False) -> None:
    identity = (
        f"#{{&&:#{{==:#{{pane_id}},{pane.pane_id}}},"
        f"#{{==:#{{pane_pid}},{pane.pane_pid}}}}}"
    )
    accepts_input = "#{&&:#{==:#{pane_dead},0},#{==:#{pane_in_mode},0}}"
    condition = f"#{{&&:{identity},{accepts_input}}}"
    refusal = f"display-message -p {_REFUSAL}"
    if bracketed:
        # The answer says whether only the sign is missing. It is asked in the same tmux command as the paste.
        refusal = f"display-message -p -t {pane.pane_id} '{_REFUSAL} {condition} #{{version}}'"
        condition = f"#{{&&:{condition},#{{==:#{{bracket_paste_flag}},1}}}}"
    code, output = await tmux.run("if-shell", "-F", "-t", pane.pane_id, condition, command, refusal)
    answer = output.decode("utf-8", "replace").split()
    if not code and answer[:2] == [_REFUSAL, "1"]:
        raise BracketedPasteOff(" ".join(answer[2:]))
    if code or answer[:1] == [_REFUSAL]:
        raise PaneInputRefused("Supervisor pane refused input")


async def _send_text(tmux: PaneTmux, pane: BoundPane, text: str, *, bracketed: bool = False) -> None:
    name = f"s5-{pane.session_id}-{secrets.token_hex(8)}"
    data = text.encode("utf-8")
    try:
        code, _ = await tmux.run("load-buffer", "-b", name, "-", stdin=data)
        if code:
            raise PaneInputRefused("Supervisor tmux could not load input")
        # -d removes the successful buffer, and -r preserves literal newlines.
        # -p adds the paste brackets that keep a chat text from being submitted at its line breaks.
        flags = "-p -d -r" if bracketed else "-d -r"
        await _write_to_pane(tmux, pane, f"paste-buffer {flags} -b {name} -t {pane.pane_id}", bracketed=bracketed)
    except BaseException:
        with suppress(OSError, TimeoutError):
            await tmux.run("delete-buffer", "-b", name)
        raise


async def send_input(tmux: PaneTmux, pane: BoundPane, items: Iterable[InputItem]) -> None:
    """Pass text through stdin and use only fixed key names in command arguments."""
    for kind, value in coalesce_text(items):
        if kind == "text":
            if value:
                await _send_text(tmux, pane, value)
        elif kind == "key" and value in ALLOWED_KEYS:
            await _write_to_pane(tmux, pane, f"send-keys -t {pane.pane_id} {value}")
        else:
            raise ValueError("Invalid Supervisor input item")


def clean_chat_text(text: str) -> str:
    """The form in which a chat text may reach a pane. Without ESC and C1 codes it cannot forge the end of the paste.

    It ends in a space or a line break: after a last ``@word`` or ``$word`` Codex opens a menu, and Enter does not send.
    """
    cleaned = _NOT_IN_CHAT.sub("", text.replace("\r\n", "\n").replace("\t", " "))
    return cleaned if cleaned.endswith((" ", "\n")) else cleaned + " "


async def paste_block(tmux: PaneTmux, pane: BoundPane, text: str) -> None:
    """Paste one cleaned chat text as a block, without Enter. Raises ``BracketedPasteOff`` when it could be submitted early."""
    if text != clean_chat_text(text):
        raise ValueError("Chat text was not cleaned")
    await _send_text(tmux, pane, text, bracketed=True)
