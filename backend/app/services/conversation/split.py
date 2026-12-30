"""Cut a long reply into parts, and make the text of each part."""
import re

from app.services.conversation.limits import PART_MAX_CHARS, REPLY_MAX_CHARS

_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_LONGEST_MARK = f"({REPLY_MAX_CHARS}/{REPLY_MAX_CHARS})"  # a part has at least one character
_OPENING_MAX_CHARS = 1_000  # A longer opening line is repeated as its marks only.
# The mark, an opening line, one character, and a closing line, with three line breaks, fit in a part. Longer marks are
# plain text: no part closes or repeats them, and the channel can show the code as text.
_MARKS_MAX_CHARS = (PART_MAX_CHARS - len(_LONGEST_MARK) - 3 - 1) // 2
# The best place first: after blank lines, after a line, after a space.
_PLACES = tuple(re.compile(pattern) for pattern in (r"\n(?:[ \t\r]*\n)+", r"\n", r"\s"))


def _open_fence(text: str, opened: tuple[str, str] | None = None) -> tuple[str, str] | None:
    """The opening line and the marks of the fence that is open after ``text``. ``opened`` is the one before it."""
    for line in text.split("\n"):
        if not (match := _FENCE.fullmatch(line)):
            continue
        marks, rest = match.groups()
        if opened is None:
            # With a backtick in the rest, it is code inside a line.
            if len(marks) <= _MARKS_MAX_CHARS and (marks[0] == "~" or "`" not in rest):
                opened = (line, marks)
        elif marks.startswith(opened[1]) and not rest.strip():
            opened = None
    return opened


def _framed(text: str, opened: tuple[str, str] | None, mark: str) -> str:
    """The text with its mark, and with the lines that keep a cut code fence whole."""
    if opened:
        line, marks = opened
        text = f"{line if len(line) <= _OPENING_MAX_CHARS else marks}\n{text}"
    if after := _open_fence(text):
        text += after[1] if text.endswith("\n") else f"\n{after[1]}"
    return f"{mark}\n{text}"


def part_text(body: str, start: int, end: int, mark: str) -> str:
    return _framed(body[start:end], _open_fence(body[:start]), mark)


def _cut(body: str, start: int, limit: int) -> int:
    for place in _PLACES:
        ends = [match.end() for match in place.finditer(body, start, limit)]
        if ends and body[start:ends[-1]].strip():  # a part has more than spaces
            return ends[-1]
    return limit


def split(body: str) -> list[tuple[int, int]]:
    """The start and end of each part. Together they are the whole body, and no part text is above the limit."""
    if len(body) <= PART_MAX_CHARS:
        return [(0, len(body))]
    parts, start = [], 0
    line, opened = 0, None  # the start of the line that has ``start``, and the fence that is open there
    while start < len(body):
        before = _open_fence(body[line:start], opened)
        limit = start + PART_MAX_CHARS
        while True:
            end = len(body) if limit >= len(body) else _cut(body, start, limit)
            too_many = len(_framed(body[start:end], before, _LONGEST_MARK)) - PART_MAX_CHARS
            if too_many <= 0:
                break
            limit = end - too_many
        parts.append((start, end))
        next_line = body.rfind("\n", line, end) + 1 or line
        opened = _open_fence(body[line:next_line], opened)
        start, line = end, next_line
    return parts
