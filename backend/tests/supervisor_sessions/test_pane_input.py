import random

import pytest

from app.services.supervisor_sessions.pane_input import (
    ALLOWED_KEYS,
    MAX_PENDING_BYTES,
    SEQUENCES,
    InputBatch,
    InputDecoder,
)


@pytest.mark.parametrize(("sequence", "name"), SEQUENCES.items())
def test_allowlisted_sequence_at_every_frame_boundary(sequence, name):
    for boundary in range(len(sequence) + 1):
        decoder = InputDecoder()
        assert decoder.feed(sequence[:boundary]) + decoder.feed(sequence[boundary:]) == [("key", name)]
        assert decoder.flush() == []


@pytest.mark.parametrize("character", ["é", "界", "🦊"])
def test_split_utf8_at_every_frame_boundary(character):
    encoded = character.encode()
    for boundary in range(1, len(encoded)):
        decoder = InputDecoder()
        assert decoder.feed(encoded[:boundary]) == []
        assert decoder.feed(encoded[boundary:]) == [("text", character)]


@pytest.mark.parametrize("partial", [b"\x1b[", b"\x1b[5", b"\x1b]unfinished", b"\xf0\x9f"])
def test_flush_discards_other_incomplete_input(partial):
    decoder = InputDecoder()
    assert decoder.feed(partial) == decoder.flush() == []
    assert decoder.feed(b"next") == [("text", "next")]


def test_lone_escape_flushes_once():
    decoder = InputDecoder()
    assert decoder.feed(b"\x1b") == []
    assert decoder.flush() == [("key", "Escape")]
    assert decoder.flush() == []


@pytest.mark.parametrize("introducer", [b"P", b"X", b"^", b"_"])
def test_non_osc_string_consumes_internal_bell(introducer):
    decoder = InputDecoder()
    assert decoder.feed(b"\x1b" + introducer + b"hidden\x07") == []
    assert decoder.feed(b"hidden\x1b") == []
    assert decoder.feed(b"\\visible") == [("text", "visible")]


@pytest.mark.parametrize("terminator", [b"\x07", b"\x1b\\"])
def test_split_osc_drops_the_entire_string(terminator):
    decoder = InputDecoder()
    assert decoder.feed(b"\x1b]") == []
    assert decoder.feed(b"hidden") == []
    assert decoder.feed(terminator + b"visible") == [("text", "visible")]


def test_overlong_control_string_discards_until_its_terminator():
    decoder = InputDecoder()
    assert decoder.feed(b"\x1b]" + b"x" * 4097) == []
    assert decoder.feed(b"hidden\x1b") == []
    assert decoder.feed(b"\\visible") == [("text", "visible")]


def test_unterminated_osc_keeps_at_most_the_partial_input_limit():
    decoder = InputDecoder()
    assert decoder.feed(b"\x1b]") == []
    for _ in range(4):
        assert decoder.feed(b"x" * (MAX_PENDING_BYTES // 2)) == []
        assert len(decoder._pending) <= MAX_PENDING_BYTES


def test_escape_inside_a_discarded_control_string_does_not_flush_as_key():
    decoder = InputDecoder()
    assert decoder.feed(b"\x1b]" + b"x" * (MAX_PENDING_BYTES + 1)) == []
    assert decoder.feed(b"\x1b") == []
    assert decoder.flush() == []
    assert decoder.feed(b"next") == [("text", "next")]


def test_unmapped_insert_sequence_does_not_emit_a_key():
    assert InputDecoder().feed(b"\x1b[2~") == []


def test_mouse_report_drops_all_three_payload_bytes_when_split():
    decoder = InputDecoder()
    assert decoder.feed(b"\x1b[M!") == []
    assert decoder.feed(b"\x1b") == []
    assert decoder.feed(b"~visible") == [("text", "visible")]


def test_controls_and_malformed_utf8_preserve_following_text():
    decoder = InputDecoder()
    assert decoder.feed(b"\x00\x1c\x1d\x1e\x1f\xff\xf0") == []
    assert decoder.feed(b"ok\x03\r\t\x7f") == [
        ("text", "ok"), ("key", "C-c"), ("key", "Enter"), ("key", "Tab"), ("key", "BSpace"),
    ]


def test_seeded_input_outputs_printable_characters_or_allowlisted_keys():
    rng = random.Random(2375)
    decoder = InputDecoder()
    for _ in range(10_000):
        data = rng.randbytes(rng.randrange(64))
        boundary = rng.randrange(len(data) + 1)
        items = decoder.feed(data[:boundary]) + decoder.feed(data[boundary:]) + decoder.flush()
        for kind, value in items:
            assert value in ALLOWED_KEYS if kind == "key" else kind == "text" and value.isprintable()


def test_batch_coalesces_adjacent_text_and_keeps_keys_in_order():
    batch = InputBatch()
    assert batch.feed(b"a", now=0) == ([], None)
    assert batch.feed(b"b\x1b[A", now=0.0004) == ([], None)
    assert batch.feed(b"c", now=0.0007) == ([], None)
    assert batch.next_flush_at == 0.001
    assert batch.flush(now=0.001) == [("text", "ab"), ("key", "Up"), ("text", "c")]
    assert batch.next_flush_at is None


def test_idle_escape_flushes_after_input_deadline():
    batch = InputBatch()
    assert batch.feed(b"\x1b", now=0) == ([], None)
    assert batch.next_flush_at == 0.050
    assert batch.flush(now=0.049) == []
    assert batch.flush(now=0.060) == [("key", "Escape")]


@pytest.mark.parametrize("frames", [
    [(0, b"\x1byes\r")],
    [(0, b"\x1b"), (0.010, b"yes\r")],
    [(0, b"\x1b"), (0.150, b"yes\r")],
], ids=["one-read", "within-escape-window", "after-escape-window"])
def test_escape_then_type_and_enter_delivers_the_whole_text(frames):
    batch = InputBatch()
    items = []
    for now, frame in frames:
        ready, notice = batch.feed(frame, now=now)
        assert notice is None
        items.extend(ready)
    items.extend(batch.flush(now=0.200))
    assert items == [("key", "Escape"), ("text", "yes"), ("key", "Enter")]


def test_escape_before_printable_unicode_preserves_text_with_or_without_enter():
    for enter in (False, True):
        decoder = InputDecoder()
        text = "é界"
        assert decoder.feed(b"\x1b") == []
        suffix = b"\r" if enter else b""
        expected = [("key", "Escape"), ("text", text)]
        if enter:
            expected.append(("key", "Enter"))
        assert decoder.feed(text.encode() + suffix) == expected


def test_escape_preserves_a_split_utf8_character():
    decoder = InputDecoder()
    assert decoder.feed(b"\x1b\xc3") == [("key", "Escape")]
    assert decoder.feed(b"\xa9") == [("text", "é")]


def test_unprintable_escaped_text_without_enter_is_not_sent_in_part():
    decoder = InputDecoder()
    assert decoder.feed("\x1bye\u200bs".encode()) == []


@pytest.mark.parametrize("frame", [
    b"yes\xff\r",
    b"\x1byes\xe2\x82\r",
    "ye\u200bs\r".encode(),
])
def test_incomplete_literal_submit_emits_neither_text_nor_enter(frame):
    decoder = InputDecoder()
    assert decoder.feed(frame) == []
    assert decoder.feed(b"\r") == [("key", "Enter")]


@pytest.mark.parametrize(("frame", "known_keys"), [
    (b"[yes\r", []),
    (b"Oyes\r", []),
    (b"[A\r", [("key", "Up")]),
    (b"[\r", []),
    (b"[1\r", []),
    (b"O\r", []),
    (b" \r", []),
])
@pytest.mark.parametrize("split_escape", [False, True], ids=["joined-escape", "split-escape"])
@pytest.mark.parametrize(("following", "items"), [
    (b"yes\r", [("text", "yes"), ("key", "Enter")]),
    (b"\r", [("key", "Enter")]),
], ids=["next-submission", "independent-enter"])
def test_ambiguous_escape_text_suppresses_the_same_frame_submit(
    frame, known_keys, split_escape, following, items,
):
    batch = InputBatch()
    if split_escape:
        assert batch.feed(b"\x1b", now=0) == ([], None)
    else:
        frame = b"\x1b" + frame
    assert batch.feed(frame, now=0.010) == ([], None)
    assert batch.feed(following, now=0.020) == (known_keys, None)
    assert batch.flush(now=0.030) == items


@pytest.mark.parametrize(("introducer", "terminator"), [(b"]", b"\x07"), (b"P", b"\x1b\\")])
def test_carriage_return_in_split_control_string_remains_discarded(introducer, terminator):
    decoder = InputDecoder()
    assert decoder.feed(b"\x1b" + introducer) == []
    assert decoder.feed(b"hidden\r") == []
    assert decoder.feed(terminator + b"visible\r") == [("text", "visible"), ("key", "Enter")]


@pytest.mark.parametrize("mouse_start", [b"[M\r", b"[M!\r"], ids=["two-bytes-left", "one-byte-left"])
@pytest.mark.parametrize("submission", [b"no\r", b"yes\r", b"\x1byes\r"])
def test_submission_overlapping_a_mouse_report_emits_neither_text_nor_enter(mouse_start, submission):
    batch = InputBatch()
    assert batch.feed(b"\x1b", now=0) == ([], None)
    assert batch.feed(mouse_start, now=0.010) == ([], None)
    assert batch.feed(submission, now=0.020) == ([], None)
    assert batch.flush(now=0.030) == []
    assert batch.feed(b"\r", now=0.035) == ([], None)
    assert batch.flush(now=0.040) == [("key", "Enter")]


@pytest.mark.parametrize("mouse_start", [b"[M\r", b"[M!\r"])
@pytest.mark.parametrize("split_escape", [False, True], ids=["joined-escape", "split-escape"])
def test_independent_enter_after_rejected_mouse_submit(mouse_start, split_escape):
    decoder = InputDecoder()
    if split_escape:
        assert decoder.feed(b"\x1b") == []
    else:
        mouse_start = b"\x1b" + mouse_start
    assert decoder.feed(mouse_start) == []
    assert decoder.feed(b"\r") == [("key", "Enter")]
    assert decoder.feed(b"next\r") == [("text", "next"), ("key", "Enter")]


def test_established_mouse_report_discards_carriage_return_payload():
    decoder = InputDecoder()
    assert decoder.feed(b"\x1b[M") == []
    assert decoder.feed(b"!\r") == []
    assert decoder.feed(b"\r") == []
    assert decoder.feed(b"visible") == [("text", "visible")]
    assert decoder.feed(b"\r") == [("key", "Enter")]


def test_raw_mouse_payload_is_discarded_after_an_ambiguous_frame():
    decoder = InputDecoder()
    assert decoder.feed(b"\x1b[M!\r") == []
    assert decoder.feed(b"~visible") == [("text", "visible")]
    assert decoder.feed(b"\r") == [("key", "Enter")]


def test_split_arrow_and_independent_enter_remain_separate_keys():
    batch = InputBatch()
    assert batch.feed(b"\x1b", now=0) == ([], None)
    assert batch.feed(b"[", now=0.010) == ([], None)
    assert batch.feed(b"A", now=0.020) == ([], None)
    assert batch.feed(b"\r", now=0.0205) == ([], None)
    assert batch.flush(now=0.030) == [("key", "Up"), ("key", "Enter")]


def test_independent_enter_flushes_a_pending_escape():
    decoder = InputDecoder()
    assert decoder.feed(b"\x1b") == []
    assert decoder.feed(b"\r") == [("key", "Escape"), ("key", "Enter")]


def test_a_two_byte_unknown_escape_without_a_text_boundary_is_still_discarded():
    assert InputDecoder().feed(b"\x1bc") == []


def test_rate_limit_is_per_writer_and_renews_a_second_after_input():
    first, second = InputBatch(), InputBatch()
    assert first.feed(b"a" * 65_536, now=0) == ([], None)
    assert first.feed(b"b", now=0.0005) == ([], {"type": "input_limited"})
    assert second.feed(b"b", now=0.001) == ([], None)
    assert first.flush(now=0.008) == [("text", "a" * 65_536)]
    assert first.feed(b"c", now=0.999) == ([], {"type": "input_limited"})
    assert first.feed(b"d", now=1.0) == ([], None)
