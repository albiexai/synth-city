"""The optional harness Mail call counter protocol (#3459)."""
import re
import threading
from typing import NamedTuple
from uuid import uuid4

REPORT_HEADER = "X-Synth-City-Mail-Counts"
ACK_HEADER = "X-Synth-City-Mail-Counts-Ack"
MAX_NUMBER = 2**31 - 1
_REPORT = re.compile(rb"1,([0-9a-f]{32}),([1-9][0-9]{0,9}),([1-9][0-9]{0,9}),(0|[1-9][0-9]{0,9})")


class MailCallReport(NamedTuple):
    stream: str
    sequence: int
    calls: int
    timeouts: int

    @property
    def key(self) -> str:
        return f"{self.stream}:{self.sequence}"

    def encode(self) -> str:
        return f"1,{self.stream},{self.sequence},{self.calls},{self.timeouts}"


def parse_report(value: bytes) -> MailCallReport | None:
    if not (fields := _REPORT.fullmatch(value)):
        return None
    stream, number, calls, timeouts = fields.groups()
    sequence, completed, expired = int(number), int(calls), int(timeouts)
    if sequence <= MAX_NUMBER and expired <= completed <= MAX_NUMBER:
        return MailCallReport(stream.decode("ascii"), sequence, completed, expired)
    return None


class MailCallCounts:
    """Keep one unacknowledged report and count later calls separately."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stream = uuid4().hex
        self._sequence = 0
        self._calls = self._timeouts = 0
        self._pending: MailCallReport | None = None

    def record(self, timed_out: bool) -> None:
        with self._lock:
            self._calls += 1
            self._timeouts += timed_out

    def report(self) -> MailCallReport | None:
        with self._lock:
            if self._pending is None and self._calls:
                if self._sequence == MAX_NUMBER:
                    self._stream, self._sequence = uuid4().hex, 0
                self._sequence += 1
                calls = min(self._calls, MAX_NUMBER)
                timeouts = min(self._timeouts, calls)
                self._pending = MailCallReport(self._stream, self._sequence, calls, timeouts)
                self._calls -= calls
                self._timeouts -= timeouts
            return self._pending

    def acknowledge(self, report: MailCallReport, key: str | None) -> None:
        with self._lock:
            if self._pending is report and key == report.key:
                self._pending = None
