"""The bytes decide what a file is, and the size of the pieces changes no answer (v4.7, #3480)."""
import tracemalloc

import pytest

from app.services.conversation.file_types import FileCheck, ImageRefused

ALL = frozenset({"image", "pdf", "text"})
PDF, TEXT, PNG = ("application/pdf", "pdf"), ("text/plain", "txt"), ("image/png", "png")
UNSAFE, NOT_UTF8, WRONG, EMPTY = "file_unsafe_characters", "file_not_utf8", "file_wrong_type", "file_empty"
LONG = "<!-- " + "a synthetic comment " * 9 + "-->"


def judged(content: bytes, size: int, allowed=ALL, content_type=None):
    """The type, or the code of the refusal."""
    check = FileCheck(allowed, content_type)
    try:
        for start in range(0, len(content), size):
            check.add(content[start:start + size])
        return check.finish()
    except ImageRefused as refusal:
        return refusal.code


def around(*characters: str) -> list[bytes]:
    return [f"The first line {character} and more".encode() for character in characters]


@pytest.mark.parametrize("size", [1, 5, 10_000])
@pytest.mark.parametrize("expected, contents", [
    (PDF, [b"%PDF-1.0", b"%PDF-1.7\n\xe2\x00", b"%PDF-2.9 and more bytes"]),
    # No PDF, and judged as a text with every rule for a text.
    (TEXT, [b"%PDF-0.9 and more", b"%PDF-3.0 and more", b"%PDF-1. and more", b" %PDF-1.7 and more"]),
    (NOT_UTF8, [b"%PDF-3.0 \xe2 and more"]),
    (PNG, [b"\x89PNG\r\n\x1a\n and more"]),
    (TEXT, [b"x", b"\n", "ñ".encode(), "\ufeffa;b\n".encode(), "日本 😀\r\n\t\f".encode()]),
    (EMPTY, [b"", "\ufeff".encode()]),
], ids=["PDF", "nearly a PDF", "a broken one", "image", "text", "empty"])
def test_the_kind_of_a_file(size, expected, contents):
    assert [judged(content, size) for content in contents] == [expected] * len(contents)


@pytest.mark.parametrize("size", [1, 5, 10_000])
@pytest.mark.parametrize("expected, contents", [
    (UNSAFE, around("\x00", "\x08", "\x0b", "\x0e", "\x1b[31m", "\x1f", "\x7f", "\x80", "\x9b", "\x9f")),
    (UNSAFE, around("\u202a", "\u202e", "\u2066", "\u2069", "\U000e0000", "\U000e007f")),
    (TEXT, around("\t", "\n", "\f", "\r", " ", "~", "\xa0", "\u2029", "\u202f", "\u2065", "\u206a",
                  "\U000dffff", "\U000e0080")),
    (NOT_UTF8, [b"A latin \xf1 letter", b"\xff\xfeU\0T\0F\0-\x001\x006\0", b"A surrogate \xed\xa0\x80 half"]),
    (NOT_UTF8, ["The last letter is ñ".encode()[:-1], "The last one is 😀".encode()[:-1], b"\xef\xbb"]),
    # The first problem decides.
    (UNSAFE, [b"One line \x1b and \xff", b"<!-- \x1b --><html>"]),
    (NOT_UTF8, [b"One line \xff and \x1b", b"<!-- \xff --><html>"]),
    (WRONG, [b"<html>\x1b\xff"]),
], ids=["control", "invisible", "beside them", "other encoding", "half a character", "unsafe first", "broken first",
        "web page first"])
def test_which_text_is_safe(size, expected, contents):
    assert [judged(content, size) for content in contents] == [expected] * len(contents)


@pytest.mark.parametrize("size", [1, 5, 10_000])
@pytest.mark.parametrize("expected, contents", [
    (WRONG, ["<!DOCTYPE html><title>Sign in</title>", "<HTML lang='en'>", "\ufeff \r\n\t<html>", f"{LONG}<html>",
             f"\n{LONG}\n<!----> <!doctype HTML>", "<!--><html>", "<!-- a > b -- c --><html>"]),
    (TEXT, ["<!DOCTYPE note><title>", "<htm>", "<!doctype htm", "# A report about <html>", "<h1>Title</h1>", LONG,
            f"{LONG} A report", "<!-- <html> --> A report", "<!-- without an end <html>", "< html>"]),
], ids=["web page", "text"])
def test_a_web_page_is_no_text(size, expected, contents):
    assert [judged(content.encode(), size) for content in contents] == [expected] * len(contents)


@pytest.mark.parametrize("allowed, expected", [
    ({"image"}, [PNG, WRONG, WRONG]), ({"image", "pdf"}, [PNG, PDF, WRONG]), ({"text"}, [WRONG, WRONG, TEXT])])
def test_only_an_allowed_kind(allowed, expected):
    contents = [b"\x89PNG\r\n\x1a\n and more", b"%PDF-1.7 and more", b"A report and more"]
    assert [judged(content, 5, frozenset(allowed)) for content in contents] == expected


@pytest.mark.parametrize("content_type, expected", [
    ("image/png", [PNG, WRONG, WRONG]), ("image/jpeg", [WRONG, WRONG, WRONG]), ("application/pdf", [WRONG, PDF, WRONG]),
    ("text/csv", [WRONG, WRONG, ("text/csv", "csv")]), ("text/plain", [WRONG, WRONG, TEXT])])
def test_the_bytes_must_agree_with_the_declared_type(content_type, expected):
    """And the caller must allow its kind."""
    contents = [b"\x89PNG\r\n\x1a\n and more", b"%PDF-1.7 and more", b"A report and more"]
    assert [judged(content, 5, content_type=content_type) for content in contents] == expected
    assert {judged(content, 5, frozenset(), content_type) for content in contents} == {WRONG}


@pytest.mark.parametrize("start", [b"A report ", b"<!-- ", b" "], ids=["text", "comment", "spaces"])
def test_a_long_text_is_not_collected(start):
    check, piece = FileCheck(ALL), start * (65_536 // len(start))
    check.add(piece)
    tracemalloc.start()
    try:
        for _ in range(50):
            check.add(piece)
        assert tracemalloc.get_traced_memory()[0] < len(piece)
    finally:
        tracemalloc.stop()
    assert check.finish() == TEXT
