"""Read bounded evidence for a configured test suite at an immutable GitHub head."""

from __future__ import annotations

import asyncio
import base64
import binascii
from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatchcase
from hashlib import sha1, sha256
import re
from typing import Literal

import httpx

from app.models.repository_test_suites import RepositoryTestSuite, compile_source_regex
from app.services.github_client import GithubClient, GithubClientResponseError
from app.services.repository_test_reports import (
    InvalidTestReport,
    MAX_ARCHIVE_BYTES,
    SuiteCounts,
    matches_suite_glob,
    parse_junit_archive,
    parse_suite_check_summary,
)


Source = Literal["report", "check_output", "source", "unknown"]
MAX_SOURCE_FILES = 1024
MAX_SOURCE_FILE_BYTES = 512 * 1024
MAX_SOURCE_BYTES = 48 * 1024 * 1024
_MAX_PAGE_ITEMS = 100
_MAX_TREE_BYTES = 8 * 1024 * 1024
_READ_ERRORS = (GithubClientResponseError, httpx.HTTPError, TimeoutError)
_REPO_PART = re.compile(r"[A-Za-z0-9_.-]{1,100}")
_HEAD = re.compile(r"[0-9a-f]{40}")
_PYTHON_TEST = re.compile(r"^\s*(?:async\s+)?def\s+test_\w*\s*\(")
_SOURCE_DETECTORS = {
    "pytest": _PYTHON_TEST,
    "unittest": _PYTHON_TEST,
    "javascript": re.compile(r"""^\s*(?:it|test)(?:\.(?:only|skip|todo))?\s*\(\s*['"\x60]|^\s*(?:it|test)\.each\s*\("""),
    "playwright": re.compile(r"""^\s*test(?:\.(?:only|skip|fixme|fail))?\s*\(\s*['"\x60]"""),
    "google_test": re.compile(r"^\s*TEST(?:_F|_P)?\s*\("),
    "catch2": re.compile(r"^\s*TEST_CASE\s*\("),
    "check": re.compile(r"^\s*START_TEST\s*\("),
    "go": re.compile(r"^\s*func\s+Test(?!Main\b)\w*\s*\("),
    "rust": re.compile(r"^\s*#\[\s*test\s*\]"),
    "junit": re.compile(r"^\s*@Test\b"),
    "xunit": re.compile(r"^\s*\[\s*(?:Fact|Test)\b"),
}


class EvidenceUnavailable(ValueError):
    """The evidence cannot be attributed or read, with a safe reason code."""


@dataclass(frozen=True)
class RepositoryTestEvidence:
    repository: str
    workflow: str
    job: str
    head_sha: str
    source: Source
    counts: SuiteCounts | None
    job_seconds: float | None = None
    run_id: int | None = None
    run_attempt: int | None = None
    job_id: int | None = None
    artifact_id: int | None = None
    check_run_id: int | None = None
    limitations: tuple[str, ...] = ()
    job_started_at: datetime | None = None
    job_completed_at: datetime | None = None


@dataclass(frozen=True)
class _BoundJob:
    repository_id: int
    run_id: int
    run_attempt: int
    job_id: int
    check_run_id: int | None
    start: datetime
    end: datetime
    other_jobs: list[dict]


def _provider_id(value) -> bool:
    return type(value) is int and 0 < value < 2**63


def _equal_id(value, expected: int) -> bool:
    return type(value) is int and value == expected


def _time(value) -> datetime | None:
    if isinstance(value, str) and len(value) <= 64:
        try:
            time = datetime.fromisoformat(value)
        except ValueError:
            return None
        if time.tzinfo is not None:
            return time
    return None


async def _complete_list(client: GithubClient, endpoint: str, key: str, token: str) -> list[dict]:
    page = await client.read_test_evidence_object(
        endpoint, token=token, params={"per_page": _MAX_PAGE_ITEMS},
    )
    entries = page.get(key)
    total = page.get("total_count")
    if (
        not isinstance(entries, list) or type(total) is not int
        or total != len(entries) or total > _MAX_PAGE_ITEMS
        or any(not isinstance(item, dict) for item in entries)
    ):
        raise EvidenceUnavailable("bounded_list_incomplete")
    return entries


async def _bind_job(
    client: GithubClient, prefix: str, repository: str, suite: RepositoryTestSuite,
    head_sha: str, run_id: int, run_attempt: int, token: str,
) -> _BoundJob:
    attempt = f"{prefix}/actions/runs/{run_id}/attempts/{run_attempt}"
    run = await client.read_test_evidence_object(attempt, token=token)
    repo = run.get("repository")
    if (
        not isinstance(repo, dict) or not _provider_id(repo.get("id"))
        or str(repo.get("full_name", "")).casefold() != repository.casefold()
        or not _equal_id(run.get("id"), run_id) or not _equal_id(run.get("run_attempt"), run_attempt)
        or run.get("head_sha") != head_sha or run.get("name") != suite.workflow
        or run.get("status") != "completed"
    ):
        raise EvidenceUnavailable("run_identity_unconfirmed")
    jobs = await _complete_list(client, f"{attempt}/jobs", "jobs", token)
    matching = [job for job in jobs if job.get("name") == suite.job]
    if len(matching) != 1:
        raise EvidenceUnavailable("job_ambiguous" if matching else "job_not_found")
    job = matching[0]
    start, end = _time(job.get("started_at")), _time(job.get("completed_at"))
    if (
        not _provider_id(job.get("id")) or not _equal_id(job.get("run_id"), run_id)
        or not _equal_id(job.get("run_attempt"), run_attempt) or job.get("head_sha") != head_sha
        or job.get("workflow_name") != suite.workflow or job.get("status") != "completed"
        or job.get("conclusion") not in {"success", "failure", "neutral"}
        or start is None or end is None or end < start
    ):
        raise EvidenceUnavailable("job_identity_or_time_unconfirmed")
    check = re.fullmatch(
        rf"https://api\.github\.com{re.escape(prefix)}/check-runs/([1-9][0-9]{{0,18}})",
        str(job.get("check_run_url", "")), re.IGNORECASE,
    )
    check_id = int(check[1]) if check else None
    return _BoundJob(
        repo["id"], run_id, run_attempt, job["id"], check_id, start, end,
        [item for item in jobs if item is not job],
    )


def _overlaps_other_job(instant: datetime, jobs: list[dict]) -> bool:
    for job in jobs:
        if job.get("conclusion") == "skipped":
            continue
        start, end = _time(job.get("started_at")), _time(job.get("completed_at"))
        if start is None or end is None or end < start or start <= instant <= end:
            return True
    return False


async def _read_report(
    client: GithubClient, prefix: str, suite: RepositoryTestSuite,
    head_sha: str, job: _BoundJob, token: str,
) -> tuple[SuiteCounts, int]:
    endpoint = f"{prefix}/actions/runs/{job.run_id}/artifacts"
    artifacts = await _complete_list(client, endpoint, "artifacts", token)
    candidates = []
    for artifact in artifacts:
        name = artifact.get("name")
        if not isinstance(name, str) or (suite.artifact_glob and not fnmatchcase(name, suite.artifact_glob)):
            continue
        if artifact.get("expired") is True:
            continue
        metadata = artifact.get("workflow_run")
        created = _time(artifact.get("created_at"))
        if (
            not isinstance(metadata, dict) or not _equal_id(metadata.get("id"), job.run_id)
            or not _equal_id(metadata.get("repository_id"), job.repository_id) or metadata.get("head_sha") != head_sha
            or created is None or artifact.get("expired") is not False
        ):
            raise EvidenceUnavailable("artifact_identity_unconfirmed")
        if job.start <= created <= job.end:
            if not suite.artifact_glob and _overlaps_other_job(created, job.other_jobs):
                raise EvidenceUnavailable("artifact_ambiguous")
            candidates.append(artifact)
    if len(candidates) != 1:
        raise EvidenceUnavailable("artifact_ambiguous" if candidates else "artifact_unavailable")
    artifact = candidates[0]
    identifier, size = artifact.get("id"), artifact.get("size_in_bytes")
    if not _provider_id(identifier) or type(size) is not int or not 0 < size <= MAX_ARCHIVE_BYTES:
        raise EvidenceUnavailable("artifact_size_or_identity_unconfirmed")
    data = await client.download_test_artifact_zip(
        f"{prefix}/actions/artifacts/{identifier}/zip",
        token=token, max_bytes=MAX_ARCHIVE_BYTES,
    )
    digest = artifact.get("digest")
    if digest is not None and digest != f"sha256:{sha256(data).hexdigest()}":
        raise EvidenceUnavailable("artifact_digest_mismatch")
    counts = parse_junit_archive(data, suite.report_glob)
    if counts is None:
        raise EvidenceUnavailable("report_glob_unmatched")
    return counts, identifier


async def _read_check(
    client: GithubClient, prefix: str, suite: RepositoryTestSuite,
    head_sha: str, job: _BoundJob, token: str,
) -> SuiteCounts:
    if job.check_run_id is None:
        raise EvidenceUnavailable("job_check_unavailable")
    check = await client.read_test_evidence_object(f"{prefix}/check-runs/{job.check_run_id}", token=token)
    app = check.get("app")
    output = check.get("output")
    if (
        not _equal_id(check.get("id"), job.check_run_id) or check.get("head_sha") != head_sha
        or check.get("name") != suite.job or check.get("status") != "completed"
        or not isinstance(app, dict) or app.get("slug") != "github-actions"
        or not isinstance(output, dict)
    ):
        raise EvidenceUnavailable("job_check_identity_unconfirmed")
    summary = output.get("summary")
    counts = parse_suite_check_summary(summary, suite.name) if isinstance(summary, str) else None
    if counts is None:
        raise EvidenceUnavailable("check_line_unavailable")
    return counts


async def _source_blob(client: GithubClient, prefix: str, sha: str, token: str) -> bytes:
    blob = await client.read_test_evidence_object(
        f"{prefix}/git/blobs/{sha}", token=token, max_bytes=MAX_SOURCE_FILE_BYTES * 2,
    )
    size, content = blob.get("size"), blob.get("content")
    if (
        blob.get("sha") != sha or blob.get("encoding") != "base64"
        or type(size) is not int or not 0 <= size <= MAX_SOURCE_FILE_BYTES
        or not isinstance(content, str)
    ):
        raise EvidenceUnavailable("source_blob_unreadable_or_oversized")
    try:
        data = base64.b64decode("".join(content.splitlines()), validate=True)
    except (ValueError, binascii.Error):
        raise EvidenceUnavailable("source_blob_unreadable") from None
    if len(data) != size:
        raise EvidenceUnavailable("source_blob_size_mismatch")
    digest = sha1(f"blob {size}\0".encode("ascii"), usedforsecurity=False)
    digest.update(data)
    if digest.hexdigest() != sha:
        raise EvidenceUnavailable("source_blob_digest_mismatch")
    return data


async def _count_source(
    client: GithubClient, owner: str, repo: str, prefix: str,
    suite: RepositoryTestSuite, head_sha: str, token: str | None,
    source_cache: dict[tuple[str, str], tuple[int, int]] | None,
) -> SuiteCounts:
    commit = await client.get_commit_snapshot(owner, repo, head_sha, token=token, max_response_bytes=2 * 1024 * 1024)
    tree = await client.get_recursive_tree(owner, repo, commit.tree_sha, token=token, max_response_bytes=_MAX_TREE_BYTES)
    entries = [
        entry.sha for entry in tree.values()
        if entry.mode in {"100644", "100755"}
        and any(matches_suite_glob(entry.path, glob) for glob in suite.source_globs)
    ]
    if not entries:
        raise EvidenceUnavailable("source_glob_unmatched")
    if len(entries) > MAX_SOURCE_FILES:
        raise EvidenceUnavailable("source_file_limit")
    matcher = (
        compile_source_regex(suite.source_regex)
        if suite.detector == "regex" else _SOURCE_DETECTORS[suite.detector]
    )
    # Identical blob content can legitimately appear in multiple matched files.
    multiplicities: dict[str, int] = {}
    for sha in entries:
        multiplicities[sha] = multiplicities.get(sha, 0) + 1
    shas = list(multiplicities)
    total_bytes = definitions = 0
    for offset in range(0, len(shas), 4):
        batch = shas[offset:offset + 4]
        cached = {sha: source_cache[(matcher.pattern, sha)] for sha in batch
                  if source_cache is not None and (matcher.pattern, sha) in source_cache}
        unread = [sha for sha in batch if sha not in cached]
        contents = await asyncio.gather(
            *(_source_blob(client, prefix, sha, token) for sha in unread), return_exceptions=True,
        )
        for sha, content in zip(unread, contents, strict=True):
            if isinstance(content, BaseException):
                raise content
            try:
                lines = content.decode("utf-8-sig").splitlines()
            except UnicodeError:
                raise EvidenceUnavailable("source_blob_encoding_unknown") from None
            counted = (len(content), sum(bool(matcher.match(line)) for line in lines))
            cached[sha] = counted
            if source_cache is not None and len(source_cache) < 8192:
                source_cache[matcher.pattern, sha] = counted
        for sha in batch:
            size, count = cached[sha]
            total_bytes += size
            if total_bytes > MAX_SOURCE_BYTES:
                raise EvidenceUnavailable("source_byte_limit")
            definitions += count * multiplicities[sha]
    return SuiteCounts(definitions)


async def observe_repository_test_evidence(
    client: GithubClient,
    owner: str,
    repo: str,
    suite: RepositoryTestSuite,
    head_sha: str,
    *,
    token: str | None,
    run_id: int | None = None,
    run_attempt: int | None = None,
    source_cache: dict[tuple[str, str], tuple[int, int]] | None = None,
) -> RepositoryTestEvidence:
    """Observe one exact job, or static definitions at one exact commit."""
    if any(not _REPO_PART.fullmatch(part) or part in {".", ".."} for part in (owner, repo)):
        raise ValueError("Invalid repository identity")
    if not _HEAD.fullmatch(head_sha):
        raise ValueError("A full lowercase commit SHA is required")
    if (run_id is not None or run_attempt is not None) and not (_provider_id(run_id) and _provider_id(run_attempt)):
        raise ValueError("An exact run ID and attempt are required together")
    repository = f"{owner}/{repo}"
    prefix = f"/repos/{repository}"
    limitations: list[str] = []
    job = None

    def result(source: Source, counts: SuiteCounts | None, *, artifact_id: int | None = None):
        runtime = (
            (job.end - job.start).total_seconds()
            if job and counts and counts.tests and source in {"report", "check_output"} else None
        )
        return RepositoryTestEvidence(
            repository, suite.workflow, suite.job, head_sha, source, counts,
            job_seconds=runtime, run_id=run_id, run_attempt=run_attempt,
            job_id=job.job_id if job else None, artifact_id=artifact_id,
            check_run_id=job.check_run_id if job else None,
            limitations=tuple(limitations),
            job_started_at=job.start if job else None, job_completed_at=job.end if job else None,
        )

    async with client.test_evidence_session() as reader:
        if run_id is not None and run_attempt is not None:
            try:
                async with asyncio.timeout(12):
                    job = await _bind_job(reader, prefix, repository, suite, head_sha, run_id, run_attempt, token)
            except EvidenceUnavailable as exc:
                limitations.append(str(exc))
            except _READ_ERRORS:
                limitations.append("run_evidence_unavailable")
        if job:
            if suite.report_glob:
                try:
                    async with asyncio.timeout(20):
                        counts, artifact_id = await _read_report(reader, prefix, suite, head_sha, job, token)
                    return result("report", counts, artifact_id=artifact_id)
                except EvidenceUnavailable as exc:
                    limitations.append(str(exc))
                except InvalidTestReport:
                    limitations.append("invalid_report")
                except _READ_ERRORS:
                    limitations.append("report_unavailable")
            try:
                async with asyncio.timeout(8):
                    return result("check_output", await _read_check(reader, prefix, suite, head_sha, job, token))
            except EvidenceUnavailable as exc:
                limitations.append(str(exc))
            except InvalidTestReport:
                limitations.append("invalid_check_line")
            except _READ_ERRORS:
                limitations.append("check_output_unavailable")
        if suite.source_globs and suite.detector:
            try:
                async with asyncio.timeout(60):
                    counts = await _count_source(reader, owner, repo, prefix, suite, head_sha, token, source_cache)
                return result("source", counts)
            except EvidenceUnavailable as exc:
                limitations.append(str(exc))
            except _READ_ERRORS:
                limitations.append("source_evidence_unavailable")
    if not limitations:
        limitations.append("no_configured_evidence")
    return result("unknown", None)
