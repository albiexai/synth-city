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
        process = await asyncio.create_subprocess_exec(
            *supervisor_tmux_command(),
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


async def _write_to_pane(tmux: PaneTmux, pane: BoundPane, command: str) -> None:
    identity = (
        f"#{{&&:#{{==:#{{pane_id}},{pane.pane_id}}},"
        f"#{{==:#{{pane_pid}},{pane.pane_pid}}}}}"
    )
    accepts_input = "#{&&:#{==:#{pane_dead},0},#{==:#{pane_in_mode},0}}"
    condition = f"#{{&&:{identity},{accepts_input}}}"
    code, output = await tmux.run(
        "if-shell", "-F", "-t", pane.pane_id, condition, command, f"display-message -p {_REFUSAL}",
    )
    if code or output.strip() == _REFUSAL.encode():
        raise PaneInputRefused("Supervisor pane refused input")


async def _send_text(tmux: PaneTmux, pane: BoundPane, text: str) -> None:
    name = f"s5-{pane.session_id}-{secrets.token_hex(8)}"
    data = text.encode("utf-8")
    try:
        code, _ = await tmux.run("load-buffer", "-b", name, "-", stdin=data)
        if code:
            raise PaneInputRefused("Supervisor tmux could not load input")
        # -d removes the successful buffer, and -r preserves literal newlines.
        await _write_to_pane(tmux, pane, f"paste-buffer -d -r -b {name} -t {pane.pane_id}")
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
