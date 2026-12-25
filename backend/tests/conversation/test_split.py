"""How a long reply is cut into parts (v4.7, #2741)."""
import random

import pytest

from app.services.conversation.limits import PART_MAX_CHARS as MAX
from app.services.conversation.split import part_text, split


def texts(body: str) -> list[str]:
    slices = split(body)
    return [part_text(body, start, end, f"({number}/{len(slices)})") for number, (start, end) in enumerate(slices, 1)]


PIECES = ["word ", "word\n", "\n\n", "\n \t\r\n", "```\n", "```py\n", "~~~~\n", "`" * 230, "```" + "x" * 230 + "\n",
          "x" * 900, "\U0001f600" * 300, " " * 700, "e\u0301"]


@pytest.mark.parametrize("body", [
    "", "x" * MAX, "x" * (MAX + 1), "\U0001f600" * 8_000, "\n" * 8_000, " " * 8_000, "`" * 8_000,
    "```" + "x" * 8_000 + "\ncode", "~~~\n" * 3_000,
    *("".join(random.Random(seed).choices(PIECES, k=150)) for seed in range(40)),
], ids=str.__len__)
def test_split_keeps_every_character(body):
    slices = split(body)
    assert "".join(body[start:end] for start, end in slices) == body
    assert [start for start, _ in slices] == [0, *(end for _, end in slices[:-1])] and slices[-1][1] == len(body)
    assert len(slices) == 1 if len(body) <= MAX else max(map(len, texts(body))) <= MAX


@pytest.mark.parametrize("body, first", [
    ("a b\n\nc d\n \ne f\ng h" + "x" * MAX, "a b\n\nc d\n \n"),
    ("a b\nc d" + "x" * MAX, "a b\n"),
    ("a b" + "x" * MAX, "a "),
    ("\n\nab" + "x" * MAX, "\n\nab" + "x" * (MAX - 14)),  # a part is never only blank
])
def test_split_takes_the_best_place(body, first):
    assert body[slice(*split(body)[0])] == first


@pytest.mark.parametrize("opening, reopened, closing", [
    ("```py", "```py", "```"), ("~~~~", "~~~~", "~~~~"), ("```" + "x" * 300, "```", "```"),
    ("`" * 30, "`" * 30, "`" * 30)])
def test_split_code_fence(opening, reopened, closing):
    """Each part closes the fence that it leaves open, and the next one opens it again."""
    body = f"Run:\n{opening}\n" + "code\n" * 1_500 + f"{closing}\nDone"
    first, second, third = texts(body)
    assert first.startswith(f"(1/3)\nRun:\n{opening}\ncode\n") and first.endswith(f"code\n{closing}")
    assert second.startswith(f"(2/3)\n{reopened}\ncode\n") and second.endswith(f"code\n{closing}")
    assert third.startswith(f"(3/3)\n{reopened}\ncode\n") and third.endswith(f"code\n{closing}\nDone")
