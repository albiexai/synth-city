"""Input for one Supervisor pane over one lasting tmux client in control mode (#3562).

On the program path each tmux command starts a program. For the commands of input one client stays attached and reads
them from its stdin. tmux keeps each command in its message log, so typed text is never part of one: tmux reads it from
a pipe in memory. Where the tmux server cannot open that pipe (a Dedicated installation: another user), the text is
loaded by a program, as before. Every other command keeps the program path, also each one whose answer holds text of
the pane.
"""
import asyncio
import logging
import os
import secrets
from collections.abc import Iterator
from contextlib import contextmanager, suppress

from . import pane_tmux

logger = logging.getLogger(__name__)

TIMEOUT = 5
_CARRIED = ("display-message ", "paste-buffer ", "send-keys ")
# No size of its own, no pane output, and no change of the session's environment.
_ATTACH = ("-C", "attach-session", "-E", "-f", "ignore-size,no-output", "-t")


def quote(word: bytes) -> str:
    """One word for tmux's parser. Each byte is an octal escape: none ends the word or the line, or is expanded."""
    return '"' + "".join(f"\\{byte:03o}" for byte in word) + '"'


def command_line(*words: str) -> str:
    return " ".join((words[0], *(quote(word.encode()) for word in words[1:])))


def control_line(args: tuple[str, ...]) -> str | None:
    """The control-mode form of a command that carries no text, or None when it keeps the program path."""
    carried = args[0] == "delete-buffer" or (
        args[0] == "if-shell" and " ; " not in args[-2] and args[-2].startswith(_CARRIED))
    return command_line(*args) if carried else None


@contextmanager
def pipe_holding(data: bytes) -> Iterator[str | None]:
    """A path that gives ``data`` once, from a pipe in memory. None when the pipe cannot hold all of it."""
    read, write = os.pipe()
    try:
        try:
            os.set_blocking(write, False)
            whole = os.write(write, data) == len(data)
        finally:
            os.close(write)
        yield f"/proc/{os.getpid()}/fd/{read}" if whole else None
    finally:
        os.close(read)


class _Client:
    """One attached client. A task takes its output at once, so tmux never has to hold it."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self.broken = False
        self.reads_pipes = False
        self._answer: asyncio.Future | None = None
        self._marker = b""
        self._lines: list[bytes] = []
        self._failed = False
        self._reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        block, body = None, []
        try:
            while line := await self.process.stdout.readline():
                line = line.removesuffix(b"\n")
                if block is None:
                    if line.startswith(b"%begin "):
                        block, body = line.split()[1:3], []
                    elif not line.startswith(b"%"):  # not a notification: tmux 3.4 reports a failed load-buffer
                        self._failed = True         # this way, after a block that ends without an error
                    continue
                if not (line.startswith((b"%end ", b"%error ")) and line.split()[1:3] == block):
                    body.append(line)
                    continue
                block = None
                if self._answer is None or self._answer.done():
                    continue
                if body == [self._marker]:
                    self._answer.set_result((int(self._failed), b"".join(part + b"\n" for part in self._lines)))
                else:
                    self._failed |= line.startswith(b"%error ")
                    self._lines.extend(body)
        except ValueError:  # a line longer than the reader takes
            pass
        finally:
            self.broken = True
            if self._answer is not None and not self._answer.done():
                self._answer.set_exception(ConnectionError("The tmux control client ended"))

    async def ask(self, line: str | None) -> tuple[int, bytes]:
        """Write one command and then a marker. Its answer is every block before the block of the marker."""
        self._marker = f"synth-{secrets.token_hex(8)}".encode()
        self._lines, self._failed = [], False
        self._answer = asyncio.get_running_loop().create_future()
        command = f"{line}\n".encode() if line else b""
        self.process.stdin.write(command + b"display-message -p " + self._marker + b"\n")
        await self.process.stdin.drain()
        return await self._answer

    async def close(self) -> None:
        self.broken = True
        self.process.stdin.close()  # the client leaves at the end of its input
        try:
            async with asyncio.timeout(1):
                await asyncio.gather(self._reader, self.process.wait())  # the output to its end, then the exit
        except TimeoutError:
            # Only this client. In a Dedicated installation it can belong to another user.
            with suppress(ProcessLookupError, PermissionError):
                self.process.kill()
        self._reader.cancel()
        await asyncio.gather(self._reader, return_exceptions=True)
        if self._answer is not None and self._answer.done() and not self._answer.cancelled():
            self._answer.exception()  # nobody else reads it after a write that failed


class ControlTmux:
    """The ``PaneTmux`` of one hub. The hub's lock gives it one command at a time."""

    def __init__(self, pane_id: str, programs: pane_tmux.PaneTmux) -> None:
        self.pane_id, self.programs = pane_id, programs
        self._client: _Client | None = None
        self._refused = False

    async def run(self, *args: str, stdin: bytes | None = None) -> tuple[int, bytes]:
        load = args[0] == "load-buffer"  # load-buffer -b NAME -
        line = control_line(args)
        client = await self._attached() if load or line is not None else None
        if client is not None and line is not None:
            return await self._ask(client, line)
        if client is not None and load and client.reads_pipes and stdin:
            with pipe_holding(stdin) as path:
                if path is not None:
                    return await self._ask(client, command_line(*args[:-1], path))
        return await self.programs.run(*args, stdin=stdin)

    async def _ask(self, client: _Client, line: str) -> tuple[int, bytes]:
        try:
            async with asyncio.timeout(TIMEOUT):
                return await client.ask(line)
        except BaseException:
            # tmux may have the command. It is never sent again; the caller sees a failure, as on the program path.
            await self.close()
            raise

    async def _attached(self) -> _Client | None:
        if self._client is not None and not self._client.broken:
            return self._client
        await self.close()
        if not self._refused:
            try:
                async with asyncio.timeout(TIMEOUT):
                    self._client = await self._attach()
            except (OSError, ValueError):
                self._refused = True  # an old tmux, or a wrapper that refuses: the program path stays
                logger.warning("supervisor_tmux_control_unavailable pane=%s", self.pane_id)
        return self._client

    async def _attach(self) -> _Client:
        # The session, not the pane: attaching to a pane would select it for everyone.
        code, output = await self.programs.run("display-message", "-p", "-t", self.pane_id, "#{session_id}")
        session = output.decode("ascii", "replace").strip()
        if code or not session.startswith("$"):
            raise OSError("The session of the Supervisor pane is unknown")
        command = await asyncio.to_thread(pane_tmux.supervisor_tmux_command)  # it can read the layout file
        process = await asyncio.create_subprocess_exec(
            *command, *_ATTACH, session,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env={name: value for name, value in os.environ.items() if name not in ("TMUX", "TMUX_PANE")},
        )
        client = _Client(process)
        try:
            code, _ = await client.ask(None)
            if code:
                raise OSError("The tmux control client could not attach")
            name = f"synth-probe-{secrets.token_hex(8)}"
            with pipe_holding(b"probe") as path:
                code, _ = await client.ask(command_line("load-buffer", "-b", name, path))
            if not code:
                client.reads_pipes = True
                await client.ask(command_line("delete-buffer", "-b", name))
        except BaseException:
            await client.close()
            raise
        return client

    async def close(self) -> None:
        """End the client. The next command of input starts a new one."""
        client, self._client = self._client, None
        if client is not None:
            await client.close()

    async def release(self) -> None:
        """No viewer is left: end the client, and try again to attach for the next one."""
        self._refused = False
        await self.close()
