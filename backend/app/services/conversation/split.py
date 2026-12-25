"""Cut a long reply into parts, and make the text of each part."""
import re

from app.services.conversation.limits import PART_MAX_CHARS

_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_LONGEST_MARK = "(999/999)"
# Of a line that a part adds: two of them must leave room for text. A longer opening line is repeated as its marks only.
# Longer marks are plain text: no part closes or repeats them. The channel can then show the code as text.
_FENCE_LINE_MAX_CHARS = 1_000
# The best place first: after blank lines, after a line, after a space.
_PLACES = tuple(re.compile(pattern) for pattern in (r"\n(?:[ \t\r]*\n)+", r"\n", r"\s"))


def _open_fence(text: str) -> tuple[str, str] | None:
    """The lines that open and close again the code fence that is still open at the end of ``text``."""
    opened = None
    for line in text.split("\n"):
        if not (match := _FENCE.fullmatch(line)):
            continue
        marks, rest = match.groups()
        if opened is None:
            # With a backtick in the rest, it is code inside a line.
            if len(marks) <= _FENCE_LINE_MAX_CHARS and (marks[0] == "~" or "`" not in rest):
                opened = (line, marks)
        elif marks.startswith(opened[1]) and not rest.strip():
            opened = None
    if opened is None:
        return None
    line, marks = opened
    return (line if len(line) <= _FENCE_LINE_MAX_CHARS else marks), marks


def part_text(body: str, start: int, end: int, mark: str) -> str:
    """The slice with its mark, and with the lines that keep a cut code fence whole."""
    text = body[start:end]
    if before := _open_fence(body[:start]):
        text = f"{before[0]}\n{text}"
    if after := _open_fence(text):
        text += after[1] if text.endswith("\n") else f"\n{after[1]}"
    return f"{mark}\n{text}"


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
    while start < len(body):
        limit = start + PART_MAX_CHARS
        while True:
            end = len(body) if limit >= len(body) else _cut(body, start, limit)
            too_many = len(part_text(body, start, end, _LONGEST_MARK)) - PART_MAX_CHARS
            if too_many <= 0:
                break
            limit = end - too_many
        parts.append((start, end))
        start = end
    return parts
