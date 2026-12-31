"""Decode and batch input for one confined Supervisor pane writer."""

import re
from collections import deque
from collections.abc import Iterable
from typing import Literal

InputItem = tuple[Literal["text", "key"], str]

SEQUENCES = {
    b"\x1b[A": "Up", b"\x1b[B": "Down", b"\x1b[C": "Right", b"\x1b[D": "Left",
    b"\x1bOA": "Up", b"\x1bOB": "Down", b"\x1bOC": "Right", b"\x1bOD": "Left",
    b"\x1b[H": "Home", b"\x1b[F": "End", b"\x1bOH": "Home", b"\x1bOF": "End",
    b"\x1b[1~": "Home", b"\x1b[4~": "End", b"\x1b[5~": "PPage", b"\x1b[6~": "NPage",
    b"\x1b[3~": "DC", b"\x1b[Z": "BTab",
}
SINGLE = {0x0D: "Enter", 0x09: "Tab", 0x7F: "BSpace"}
CONTROL_KEYS = {code: f"C-{chr(code + 96)}" for code in range(1, 27)}
ALLOWED_KEYS = frozenset({"Escape", *SINGLE.values(), *SEQUENCES.values(), *CONTROL_KEYS.values()})
MAX_INPUT_BYTES_PER_SECOND = 65_536
MAX_PENDING_BYTES = 4_096
BATCH_SECONDS = 0.001
INPUT_IDLE_SECONDS = 0.050

_ASCII_TEXT = re.compile(rb"[ -~]+")
_RAW_KEY = re.compile(rb"[\x00-\x1f\x7f]")
_ESC_STRING_INTRODUCERS = frozenset(b"]PX^_")
_ESC_INTRODUCERS = frozenset(b"[O") | _ESC_STRING_INTRODUCERS | frozenset(range(0x20, 0x30))
_LEGACY_MOUSE_PREFIX = b"\x1b[M"
_CSI_FINAL = re.compile(rb"[@-~]")
_ESC_FINAL = re.compile(rb"[0-~]")
_STRING_END = re.compile(rb"\x1b\\")
_OSC_END = re.compile(rb"\x07|\x1b\\")
_KEY_SEQUENCE_LENGTH = max(map(len, SEQUENCES))


class InputDecoder:
    """Keep bounded partial input across frames and emit only text or known keys."""

    def __init__(self) -> None:
        self._pending = b""
        self._discard: re.Pattern[bytes] | None = None
        self._rejected_mouse_submit = False

    @property
    def pending(self) -> bool:
        return bool(self._pending) or self._discard is not None

    def flush(self) -> list[InputItem]:
        lone_escape = self._discard is None and self._pending == b"\x1b"
        self._pending = b""
        self._discard = None
        self._rejected_mouse_submit = False
        return [("key", "Escape")] if lone_escape else []

    def _carry_discard(self, data: bytes, terminator: re.Pattern[bytes]) -> None:
        # A long control string can be discarded without retaining its body.
        self._discard = terminator
        self._pending = b"\x1b" if terminator in (_STRING_END, _OSC_END) and data.endswith(b"\x1b") else b""

    def _escape_end(self, data: bytes, start: int) -> int | None:
        after_escape = start + 1
        if after_escape == len(data):
            self._pending = b"\x1b"
            return None

        introducer = data[after_escape]
        body = after_escape + 1
        if data.startswith(_LEGACY_MOUSE_PREFIX, start):
            # The legacy mouse report has three opaque bytes after its introducer.
            if start + 6 <= len(data):
                return start + 6
            self._pending = data[start:]
            return None
        if introducer in b"[O":
            terminator = _CSI_FINAL
        elif introducer == ord("]"):
            terminator = _OSC_END
        elif introducer in _ESC_STRING_INTRODUCERS:
            terminator = _STRING_END
        elif 0x20 <= introducer <= 0x2F:
            terminator = _ESC_FINAL
        else:
            # Drop the unknown escape. A new escape or UTF-8 character can start here.
            return after_escape if introducer == 0x1B or introducer >= 0x80 else body

        match = terminator.search(data, body)
        if match:
            return match.end()
        if len(data) - start <= MAX_PENDING_BYTES:
            self._pending = data[start:]
        else:
            self._carry_discard(data, terminator)
        return None

    def feed(self, data: bytes) -> list[InputItem]:
        if not data:
            return []
        independent_enter = data == b"\r"
        if independent_enter and self._rejected_mouse_submit:
            self.flush()
            return [("key", "Enter")]
        self._rejected_mouse_submit = False

        pending_mouse = self._pending.startswith(_LEGACY_MOUSE_PREFIX)
        if pending_mouse and data.endswith(b"\r"):
            start = 1 if data.startswith(b"\x1b") else 0
            literal = data[start:-1]
            if literal and not _RAW_KEY.search(literal):
                # The opaque report consumes part of this possible submission. Withhold
                # the entire submission while still accounting for the remaining mouse bytes.
                data = self._pending + data
                self._pending = b""
                self._escape_end(data, 0)
                return []

        separate_escape = self._pending == b"\x1b"
        data = self._pending + data
        submit = data.endswith(b"\r") and not independent_enter
        self._pending = b""
        position = 0
        items: list[InputItem] = []
        ambiguous = False
        if self._discard is not None:
            match = self._discard.search(data)
            if not match:
                self._carry_discard(data, self._discard)
                return []
            position = match.end()
            self._discard = None
        else:
            if separate_escape and independent_enter:
                return [("key", "Escape"), ("key", "Enter")]
            escaped = data.startswith(b"\x1b")
            start = 1 if escaped else 0
            end = -1 if submit else len(data)
            literal = data[start:end]
            if (escaped or submit) and literal and not _RAW_KEY.search(literal):
                ambiguous = escaped and literal[0] in _ESC_INTRODUCERS
                whole_or_split_text = submit or separate_escape or len(literal) > 1 or literal[0] >= 0x80
                if not ambiguous and whole_or_split_text:
                    try:
                        text = literal.decode("utf-8")
                    except UnicodeDecodeError as error:
                        # A plain stream can still finish a character in its next read. A submit
                        # frame cannot wait for the missing part after its Enter.
                        if submit or error.reason != "unexpected end of data":
                            return []
                        items.append(("key", "Escape"))
                        position = start
                    else:
                        if not text.isprintable():
                            return []
                        if escaped:
                            items.append(("key", "Escape"))
                        items.append(("text", text))
                        if submit:
                            items.append(("key", "Enter"))
                        return items
        while position < len(data):
            byte = data[position]
            if byte == 0x1B:
                end = self._escape_end(data, position)
                if end is None:
                    break
                if end - position <= _KEY_SEQUENCE_LENGTH:
                    key = SEQUENCES.get(data[position:end])
                    if key is not None:
                        items.append(("key", key))
                position = end
            elif byte in SINGLE or byte in CONTROL_KEYS:
                items.append(("key", SINGLE[byte] if byte in SINGLE else CONTROL_KEYS[byte]))
                position += 1
            elif match := _ASCII_TEXT.match(data, position):
                items.append(("text", match.group().decode("ascii")))
                position = match.end()
            else:
                length = _utf8_length(byte)
                chunk = data[position:position + length]
                if len(chunk) < length and all(0x80 <= part <= 0xBF for part in chunk[1:]):
                    self._pending = chunk
                    break
                if length:
                    try:
                        character = chunk.decode("utf-8")
                    except UnicodeDecodeError:
                        position += 1
                        continue
                    if character.isprintable():
                        items.append(("text", character))
                position += length or 1
        if ambiguous:
            if submit:
                if self._pending.startswith(_LEGACY_MOUSE_PREFIX):
                    # A standalone Enter can end this rejected text frame. A report that
                    # was already pending still treats carriage returns as opaque payload.
                    self._rejected_mouse_submit = not pending_mouse
                elif data[1] not in _ESC_STRING_INTRODUCERS:
                    self._pending = b""
                    self._discard = None
            # A control introducer is also a possible start of typed text. Keep recognized
            # keys, but never send a shortened text or its same-frame Enter.
            return [item for item in items if item[0] == "key" and item[1] != "Enter"]
        return list(coalesce_text(items))


def _utf8_length(lead: int) -> int:
    if 0xC2 <= lead <= 0xDF:
        return 2
    if 0xE0 <= lead <= 0xEF:
        return 3
    if 0xF0 <= lead <= 0xF4:
        return 4
    return 0


def coalesce_text(items: Iterable[InputItem]) -> Iterable[InputItem]:
    text: list[str] = []
    for kind, value in items:
        if kind == "text":
            text.append(value)
        else:
            if text:
                yield "text", "".join(text)
                text.clear()
            yield kind, value
    if text:
        yield "text", "".join(text)


class InputBatch:
    """Per-writer rate budget and deadlines, driven by the caller's monotonic clock."""

    def __init__(self) -> None:
        self._decoder = InputDecoder()
        self._items: list[InputItem] = []
        self._batch_due_at: float | None = None
        self._decoder_due_at: float | None = None
        self._frames: deque[tuple[float, int]] = deque()
        self._bytes_in_window = 0

    @property
    def next_flush_at(self) -> float | None:
        return min((due for due in (self._batch_due_at, self._decoder_due_at) if due is not None), default=None)

    def feed(self, data: bytes, *, now: float) -> tuple[list[InputItem], dict[str, str] | None]:
        ready = self.flush(now=now)
        if not data:
            return ready, None
        while self._frames and now - self._frames[0][0] >= 1:
            _, size = self._frames.popleft()
            self._bytes_in_window -= size
        if self._bytes_in_window + len(data) > MAX_INPUT_BYTES_PER_SECOND:
            return ready, {"type": "input_limited"}
        self._frames.append((now, len(data)))
        self._bytes_in_window += len(data)

        items = self._decoder.feed(data)
        self._decoder_due_at = now + INPUT_IDLE_SECONDS if self._decoder.pending else None
        if items:
            if self._batch_due_at is None:
                self._batch_due_at = now + BATCH_SECONDS
            self._items.extend(items)
        return ready, None

    def flush(self, *, now: float) -> list[InputItem]:
        ready: list[InputItem] = []
        if self._batch_due_at is not None and now >= self._batch_due_at:
            ready, self._items = self._items, []
            self._batch_due_at = None
        if self._decoder_due_at is not None and now >= self._decoder_due_at:
            ready.extend(self._decoder.flush())
            self._decoder_due_at = None
        return list(coalesce_text(ready))
