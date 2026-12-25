"""How a long reply is cut into parts (v4.7, #2741)."""
import random

import pytest

from app.services.conversation.limits import PART_MAX_CHARS as MAX
from app.services.conversation.split import _open_fence, part_text, split


def texts(body: str) -> list[str]:
    slices = split(body)
    return [part_text(body, start, end, f"({number}/{len(slices)})") for number, (start, end) in enumerate(slices, 1)]


PIECES = ["word ", "word\n", "\n\n", "\n \t\r\n", "```\n", "```py\n", "~~~~\n", "`" * 230, "`" * 1_100,
          "```" + "x" * 1_100 + "\n", "x" * 900, "\U0001f600" * 300, " " * 700, "e\u0301"]


@pytest.mark.parametrize("body", [
    "", "x" * MAX, "x" * (MAX + 1), "\U0001f600" * 8_000, "\n" * 8_000, " " * 8_000, "`" * 8_000,
    "```" + "x" * 8_000 + "\ncode", "```" + "x" * 4_000 + "`\ntext" * 900, "~~~\n" * 3_000,
    *("".join(random.Random(seed).choices(PIECES, k=150)) for seed in range(40)),
], ids=str.__len__)
def test_split_keeps_every_character(body):
    slices = split(body)
    assert "".join(body[start:end] for start, end in slices) == body
    assert [start for start, _ in slices] == [0, *(end for _, end in slices[:-1])] and slices[-1][1] == len(body)
    if len(body) > MAX:
        assert max(map(len, texts(body))) <= MAX and not any(map(_open_fence, texts(body)))


@pytest.mark.parametrize("body, first", [
    ("a b\n\nc d\n \ne f\ng h" + "x" * MAX, "a b\n\nc d\n \n"),
    ("a b\nc d" + "x" * MAX, "a b\n"),
    ("a b" + "x" * MAX, "a "),
    ("\n\nab" + "x" * MAX, "\n\nab" + "x" * (MAX - 14)),  # a part is never only blank
])
def test_split_takes_the_best_place(body, first):
    assert body[slice(*split(body)[0])] == first


@pytest.mark.parametrize("opening, reopened, closing", [
    ("```py", "```py", "```"), ("~~~~", "~~~~", "~~~~"), ("```" + "x" * 1_100, "```", "```"),
    ("`" * 1_000, "`" * 1_000, "`" * 1_000)])
def test_split_code_fence(opening, reopened, closing):
    """Each part closes the fence that it leaves open, and the next one opens it again."""
    first, *between, last = texts(f"Run:\n{opening}\n" + "code\n" * 1_500 + f"{closing}\nDone")
    assert first.startswith(f"(1/{len(between) + 2})\nRun:\n{opening}\ncode\n") and last.endswith("\nDone")
    for text in [*between, last]:
        assert text.split("\n", 1)[1].startswith(f"{reopened}\ncode\n")
    for text in [first, *between, last.removesuffix("\nDone")]:
        assert text.endswith(f"code\n{closing}")


def test_fence_marks_that_do_not_fit_are_plain_text():
    """Two copies of them leave no room in a part. Nothing is added then, and nothing is lost."""
    marks = "`" * 1_001
    body = f"Run:\n{marks}\n" + "code\n" * 1_500 + f"{marks}\nDone"
    assert "".join(text.split("\n", 1)[1] for text in texts(body)) == body
