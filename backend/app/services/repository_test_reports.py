"""Bounded in-memory readers for test evidence payloads."""

from dataclasses import dataclass
from fnmatch import fnmatchcase
from io import BytesIO
from math import isfinite
import re
import stat
from struct import unpack_from
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo
from zlib import error as ZlibError


MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 256
MAX_CENTRAL_DIRECTORY_BYTES = 512 * 1024
MAX_EXPANDED_BYTES = 16 * 1024 * 1024
MAX_REPORT_BYTES = 2 * 1024 * 1024
MAX_ENTRY_PATH = 512
_MAX_COUNTER = 999_999_999
_UINT = re.compile(r"[0-9]{1,9}")


class InvalidTestReport(ValueError):
    """Report could not be safely interpreted."""


@dataclass(frozen=True)
class SuiteCounts:
    tests: int
    failed: int | None = None
    errors: int | None = None
    skipped: int | None = None
    report_seconds: float | None = None


def _sum_known(values):
    return sum(values) if all(value is not None for value in values) else None


def _combine(records: list[SuiteCounts]) -> SuiteCounts:
    return SuiteCounts(
        tests=sum(record.tests for record in records),
        failed=_sum_known([record.failed for record in records]),
        errors=_sum_known([record.errors for record in records]),
        skipped=_sum_known([record.skipped for record in records]),
        report_seconds=_sum_known([record.report_seconds for record in records]),
    )


def matches_suite_glob(path: str, pattern: str) -> bool:
    """Match path components, with ** accepting zero or more directories."""
    parts = path.split("/")
    positions = {0}
    for piece in pattern.split("/"):
        if not positions:
            return False
        if piece == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {
                start + 1 for start in positions
                if start < len(parts) and fnmatchcase(parts[start], piece)
            }
    return len(parts) in positions


def _tag(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _counter(text: str | None) -> int | None:
    if text is None:
        return None
    if not _UINT.fullmatch(text):
        raise InvalidTestReport("Invalid JUnit counter")
    return int(text)


def _seconds(text: str | None) -> float | None:
    if text is None:
        return None
    try:
        seconds = float(text)
    except ValueError:
        raise InvalidTestReport("Invalid JUnit runtime") from None
    if not 0 <= seconds <= _MAX_COUNTER or not isfinite(seconds):
        raise InvalidTestReport("Invalid JUnit runtime")
    return seconds


def _summary(suite: ET.Element) -> SuiteCounts:
    tests = _counter(suite.get("tests"))
    if tests is None:
        raise InvalidTestReport("JUnit report has neither test cases nor explicit counts")
    failed = _counter(suite.get("failures"))
    errors = _counter(suite.get("errors"))
    skipped = _counter(suite.get("skipped"))
    if skipped is None:
        skipped = _counter(suite.get("disabled"))
    if sum(value or 0 for value in (failed, errors, skipped)) > tests:
        raise InvalidTestReport("Inconsistent JUnit counters")
    if tests == 0:
        failed = errors = skipped = 0
    return SuiteCounts(tests, failed, errors, skipped, _seconds(suite.get("time")))


def _count_cases(cases: list[ET.Element]) -> SuiteCounts:
    failed = errors = skipped = 0
    times = []
    for case in cases:
        tags = {_tag(child) for child in case}
        if "error" in tags:
            errors += 1
        elif "failure" in tags:
            failed += 1
        elif "skipped" in tags or case.get("status") == "notrun" or case.get("result") in {"skipped", "suppressed"}:
            skipped += 1
        times.append(_seconds(case.get("time")))
    return SuiteCounts(len(cases), failed, errors, skipped, _sum_known(times))


def parse_junit_xml(data: bytes) -> SuiteCounts:
    if len(data) > MAX_REPORT_BYTES:
        raise InvalidTestReport("JUnit report exceeds its byte limit")
    try:
        document = data.decode("utf-8-sig")
        if "<!DOCTYPE" in document or "<!ENTITY" in document:
            raise InvalidTestReport("JUnit DTD and entity declarations are forbidden")
        root = ET.fromstring(document)
    except (UnicodeError, ET.ParseError):
        raise InvalidTestReport("Invalid JUnit XML") from None
    if _tag(root) not in {"testsuite", "testsuites"}:
        raise InvalidTestReport("XML does not contain a JUnit suite")
    # Child suites supply their own observations. Count only direct cases at
    # each level, so a suite roll-up never competes with its descendants.
    pending = [root]
    counts = []
    while pending:
        suite = pending.pop()
        children = [child for child in suite if _tag(child) in {"testsuite", "testsuites"}]
        cases = [child for child in suite if _tag(child) == "testcase"]
        if cases:
            count = _count_cases(cases)
            declared = _counter(suite.get("tests")) if not children else None
            if declared is not None and declared != count.tests:
                raise InvalidTestReport("JUnit case count disagrees with suite count")
            duration = _seconds(suite.get("time")) if not children else None
            counts.append(SuiteCounts(
                count.tests, count.failed, count.errors, count.skipped,
                duration if duration is not None else count.report_seconds,
            ))
        elif not children:
            counts.append(_summary(suite))
        pending.extend(children)
    result = _combine(counts)
    duration = _seconds(root.get("time"))
    return SuiteCounts(
        result.tests, result.failed, result.errors, result.skipped,
        duration if duration is not None else result.report_seconds,
    )


def _zip_entry_count(data: bytes) -> int:
    # Validate the central directory envelope before zipfile allocates entries.
    # These limits fit the classic ZIP format.
    end = data.rfind(b"PK\x05\x06", max(0, len(data) - 65_557))
    if end < 0 or len(data) - end < 22:
        raise InvalidTestReport("ZIP directory is missing")
    disk, start_disk, disk_count, count, size, offset, comment_size = unpack_from("<4H2IH", data, end + 4)
    if (
        disk or start_disk or disk_count != count or count > MAX_ARCHIVE_ENTRIES
        or size > MAX_CENTRAL_DIRECTORY_BYTES or offset + size != end
        or end + 22 + comment_size != len(data)
    ):
        raise InvalidTestReport("Unsupported or oversized ZIP directory")
    return count


def _safe_zip_path(entry: ZipInfo) -> str:
    path = entry.orig_filename.removesuffix("/")
    file_type = stat.S_IFMT(entry.external_attr >> 16) if entry.create_system == 3 else 0
    allowed_type = stat.S_IFDIR if entry.is_dir() else stat.S_IFREG
    if (
        not path or len(path) > MAX_ENTRY_PATH or "\\" in path or ":" in path
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
        or any(part in {"", ".", ".."} for part in path.split("/"))
        or file_type not in {0, allowed_type}
        or entry.flag_bits & 1
        or entry.compress_type not in {ZIP_STORED, ZIP_DEFLATED}
    ):
        raise InvalidTestReport("Unsafe ZIP entry")
    return path


def parse_junit_archive(data: bytes, report_glob: str) -> SuiteCounts | None:
    """Return counts from selected XML entries, or None if there are no matches."""
    if len(data) > MAX_ARCHIVE_BYTES:
        raise InvalidTestReport("ZIP exceeds its byte limit")
    declared_count = _zip_entry_count(data)
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) != declared_count or sum(entry.file_size for entry in entries) > MAX_EXPANDED_BYTES:
                raise InvalidTestReport("ZIP exceeds its entry or expansion limit")
            paths = set()
            reports = []
            for entry in entries:
                path = _safe_zip_path(entry)
                if path in paths:
                    raise InvalidTestReport("Duplicate ZIP entry path")
                paths.add(path)
                if not entry.is_dir() and matches_suite_glob(path, report_glob):
                    if entry.file_size > MAX_REPORT_BYTES:
                        raise InvalidTestReport("JUnit entry exceeds its byte limit")
                    reports.append(entry)

            counts = []
            for entry in reports:
                with archive.open(entry) as stream:
                    counts.append(parse_junit_xml(stream.read(MAX_REPORT_BYTES + 1)))
            return _combine(counts) if counts else None
    except (BadZipFile, EOFError, OSError, RuntimeError, ZlibError):
        raise InvalidTestReport("Invalid ZIP data") from None


_CHECK_LINE = re.compile(
    r"test-suite: name=(.+) tests=([0-9]{1,9}) failed=([0-9]{1,9}) skipped=([0-9]{1,9})"
)


def parse_suite_check_summary(text: str, suite_name: str) -> SuiteCounts | None:
    prefix = f"test-suite: name={suite_name} tests="
    matching = []
    for line in text.splitlines():
        match = _CHECK_LINE.fullmatch(line)
        if match and match[1] == suite_name:
            matching.append(match)
        elif match is None and line.startswith(prefix):
            raise InvalidTestReport("Malformed test-suite check line")
    if not matching:
        return None
    if len(matching) != 1:
        raise InvalidTestReport("Duplicate test-suite check line")
    tests, failed, skipped = (int(value) for value in matching[0].groups()[1:])
    if failed + skipped > tests:
        raise InvalidTestReport("Inconsistent check-line counters")
    return SuiteCounts(tests, failed=failed, skipped=skipped)
