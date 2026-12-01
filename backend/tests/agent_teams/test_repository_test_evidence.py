"""Synthetic archives and exact GitHub metadata for repository suite evidence."""

import base64
from hashlib import sha1, sha256
from io import BytesIO
import stat
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import httpx
import pytest

from app.models.repository_test_suites import RepositoryTestSuite
from app.services.github_client import GithubClient
from app.services.repository_test_evidence import observe_repository_test_evidence
from app.services import repository_test_reports as reports
from app.services.repository_test_reports import (
    InvalidTestReport, SuiteCounts, parse_junit_archive, parse_junit_xml, parse_suite_check_summary,
)


_CTEST = b"""<testsuite name="Native" tests="3" failures="1" skipped="1" time="0.9">
<testcase name="passes" time="0.4"/>
<testcase name="fails" time="0.5"><failure message="synthetic result"/></testcase>
<testcase name="omitted" time="0"><skipped/></testcase>
</testsuite>"""
_GTEST = b"""<testsuites name="AllTests" tests="3" failures="1" time="0.7">
<testsuite name="Fixture" tests="3">
<testcase name="Enabled" status="run" result="completed" time="0.3"/>
<testcase name="Failed" status="run" result="completed" time="0.4"><failure/></testcase>
<testcase name="Disabled" status="notrun" result="suppressed" time="0"/>
</testsuite></testsuites>"""
_HEAD = "a" * 40
_TREE = "b" * 40
_PREFIX = "/repos/example/native"
_JOB = "CTest (shard 1)"
_WORKFLOW = "Native CI"
_TOKEN = "synthetic-github-token"
_TEST_FILE = b"// TEST_F(Suite, Comment)\nTEST_F(Suite, First) {}\nTEST_P(Suite, Second) {}\n"
_BLOB = sha1(f"blob {len(_TEST_FILE)}\0".encode("ascii") + _TEST_FILE, usedforsecurity=False).hexdigest()


def _zip(entries):
    data = BytesIO()
    with ZipFile(data, "w", ZIP_DEFLATED) as archive:
        for name, body in entries:
            archive.writestr(name, body)
    return data.getvalue()


def _suite(**updates):
    return RepositoryTestSuite(**{
        "name": "Native tests", "workflow": _WORKFLOW, "job": _JOB,
        "report_glob": "**/junit*.xml", "artifact_glob": "ctest-shard-1-*",
        **updates,
    })


class _Github:
    def __init__(self):
        self.archive = _zip([("reports/junit.xml", _CTEST)])
        self.mode = "report"
        self.overrides: dict[str, dict] = {}
        self.duplicate_source = False
        self.downloads = []
        self.requests = []
        self.storage = "https://synthetic.blob.core.windows.net/results/archive.zip?fixture=synthetic"

    def __call__(self, request):
        self.requests.append(request.url.path)
        if request.url.host != "api.github.com":
            assert request.headers.get("authorization") is None
            assert request.headers.get("cookie") is None
            assert str(request.url) == self.storage
            self.downloads.append(request.url.path)
            return httpx.Response(200, content=self.archive)
        assert request.headers.get("authorization") == f"Bearer {_TOKEN}"
        path = request.url.path.removeprefix(_PREFIX)
        if path == "/actions/runs/10/attempts/2":
            return httpx.Response(200, json={
                "repository": {"id": 20, "full_name": "example/native"},
                "id": 10, "run_attempt": 2, "head_sha": _HEAD, "name": _WORKFLOW, "status": "completed",
                **self.overrides.get("run", {}),
            })
        if path == "/actions/runs/10/attempts/2/jobs":
            assert request.url.params["per_page"] == "100"
            common = {
                "run_id": 10, "run_attempt": 2, "head_sha": _HEAD, "workflow_name": _WORKFLOW,
                "status": "completed", "conclusion": "success",
            }
            jobs = [
                {
                    **common, "id": 30, "name": _JOB, "started_at": "2026-01-01T12:00:00Z",
                    "completed_at": "2026-01-01T12:05:01Z",
                    "check_run_url": f"https://api.github.com{_PREFIX}/check-runs/31",
                    **self.overrides.get("job", {}),
                },
                {
                    **common, "id": 40, "name": "CTest (shard 2)", "started_at": "2026-01-01T12:00:00Z",
                    "completed_at": "2026-01-01T12:05:00Z",
                },
                {
                    **common, "id": 50, "name": "Required gate", "started_at": "2026-01-01T12:05:02Z",
                    "completed_at": "2026-01-01T12:20:00Z",
                },
            ]
            return httpx.Response(200, json={"total_count": len(jobs), "jobs": jobs})
        if path == "/actions/runs/10/artifacts":
            artifact = {
                "id": 60, "name": "ctest-shard-1-attempt-2", "expired": False,
                "created_at": "2026-01-01T12:04:59Z", "size_in_bytes": len(self.archive),
                "workflow_run": {
                    "id": 10, "repository_id": 20, "head_sha": _HEAD,
                    **self.overrides.get("artifact", {}),
                },
                "digest": f"sha256:{sha256(self.archive).hexdigest()}",
            }
            old = {**artifact, "id": 61, "name": "ctest-shard-1-attempt-1", "created_at": "2026-01-01T11:04:59Z"}
            artifacts = [old, artifact] if self.mode in {"report", "ambiguous", "zip"} else []
            if self.mode == "ambiguous":
                artifacts.append({**artifact, "id": 62, "name": "ctest-shard-1-second-copy"})
            return httpx.Response(200, json={"total_count": len(artifacts), "artifacts": artifacts})
        if path == "/actions/artifacts/60/zip":
            return httpx.Response(302, headers={"Location": self.storage, "Set-Cookie": "synthetic=cookie"})
        if path == "/check-runs/31":
            summaries = {
                "check": "CI output\n" "test-suite: name=Native tests tests=8 failed=2 skipped=3",
                "zero": "test-suite: name=Native tests tests=0 failed=0 skipped=0",
            }
            return httpx.Response(200, json={
                "id": 31, "name": _JOB, "head_sha": _HEAD, "status": "completed",
                "app": {"slug": "github-actions"}, "output": {"summary": summaries.get(self.mode, "CI output")},
                **self.overrides.get("check", {}),
            })
        if path == f"/git/commits/{_HEAD}":
            return httpx.Response(200, json={"sha": _HEAD, "tree": {"sha": _TREE}})
        if path == f"/git/trees/{_TREE}":
            files = [
                {"path": "tests/unit.cpp", "mode": "100644", "type": "blob", "sha": _BLOB},
                {"path": "tests/alias.cpp", "mode": "120000", "type": "blob", "sha": "d" * 40},
            ]
            if self.duplicate_source:
                files.append({**files[0], "path": "tests/duplicate.cpp"})
            return httpx.Response(200, json={"sha": _TREE, "truncated": False, "tree": files})
        assert path == f"/git/blobs/{_BLOB}"
        return httpx.Response(200, json={
            "sha": _BLOB, "encoding": "base64", "size": len(_TEST_FILE),
            "content": base64.encodebytes(_TEST_FILE).decode("ascii"),
        })


async def _observe(github, suite, *, with_run=True):
    async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(github)) as http:
        return await observe_repository_test_evidence(
            GithubClient(http=http), "example", "native", suite, _HEAD, token=_TOKEN,
            **({"run_id": 10, "run_attempt": 2} if with_run else {}),
        )


def test_ctest_and_google_test_reports_count_nested_suites_once():
    assert parse_junit_xml(_CTEST) == SuiteCounts(3, 1, 0, 1, 0.9)
    assert parse_junit_xml(_GTEST) == SuiteCounts(3, 1, 0, 1, 0.7)
    assert parse_junit_xml(b'<testsuite tests="0"/>') == SuiteCounts(0, 0, 0, 0)
    with pytest.raises(InvalidTestReport):
        parse_junit_xml(b"<testsuites/>")
    archive = _zip([("junit-ctest.xml", _CTEST), ("nested/junit-gtest.xml", _GTEST), ("other.txt", b"fixture")])
    result = parse_junit_archive(archive, "**/junit*.xml")
    assert result == SuiteCounts(6, 2, 0, 2, 1.6)


def test_archive_rejects_traversal_symlinks_expansion_and_xml_declarations(monkeypatch):
    symlink = ZipInfo("nested/junit.xml")
    symlink.create_system = 3
    symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
    monkeypatch.setattr(reports, "MAX_EXPANDED_BYTES", 1024)
    for payload in (
        _zip([("../junit.xml", _CTEST)]),
        _zip([("safe/junit.xml", _CTEST), (symlink, b"target")]),
        _zip([("junit.xml", b"0" * 4096)]),
        _zip([("junit.xml", b'<!DOCTYPE testsuite><testsuite tests="0"/>')]),
    ):
        with pytest.raises(InvalidTestReport):
            parse_junit_archive(payload, "**/junit*.xml")


@pytest.mark.asyncio
async def test_exact_job_observes_report_then_check_then_source_with_own_runtime():
    github = _Github()
    suite = _suite(source_globs=["tests/**/*.cpp"], detector="google_test")
    report = await _observe(github, suite)
    assert report.source == "report"
    assert report.counts == SuiteCounts(3, 1, 0, 1, 0.9)
    assert (report.artifact_id, report.job_id, report.run_id, report.run_attempt) == (60, 30, 10, 2)
    assert report.job_seconds == 301
    assert len(github.downloads) == 1
    assert f"{_PREFIX}/check-runs/31" not in github.requests

    github.mode = "check"
    check = await _observe(github, suite)
    assert check.source == "check_output"
    assert check.counts == SuiteCounts(8, failed=2, skipped=3)
    assert (check.job_seconds, check.check_run_id) == (301, 31)
    assert "artifact_unavailable" in check.limitations
    summaries = (
        "test-suite: name=Native tests tests=8 failed=2 skipped=3\n"
        "test-suite: name=Native tests=5 failed=0 skipped=1"
    )
    assert parse_suite_check_summary(summaries, "Native") == SuiteCounts(5, failed=0, skipped=1)

    github.mode = "source"
    source = await _observe(github, suite)
    assert source.source == "source"
    assert source.counts == SuiteCounts(2)
    assert source.job_seconds is None
    assert "check_line_unavailable" in source.limitations


@pytest.mark.asyncio
async def test_ambiguous_artifacts_are_unknown_and_never_downloaded():
    github = _Github()
    overlap = await _observe(github, _suite(artifact_glob=None))
    assert overlap.source == "unknown"
    assert overlap.counts is None
    assert "artifact_ambiguous" in overlap.limitations
    github.mode = "ambiguous"
    multiple = await _observe(github, _suite())
    assert multiple.source == "unknown"
    assert "artifact_ambiguous" in multiple.limitations
    assert github.downloads == []


@pytest.mark.asyncio
async def test_zero_and_exact_identity_and_unsafe_storage_redirect():
    github = _Github()
    github.mode = "zero"
    zero = await _observe(github, _suite(source_globs=["tests/**/*.cpp"], detector="google_test"))
    assert zero.source == "check_output"
    assert zero.counts == SuiteCounts(0, failed=0, skipped=0)
    assert zero.job_seconds is None
    assert f"{_PREFIX}/git/commits/{_HEAD}" not in github.requests

    mismatches = (
        ("run", {"repository": {"id": 20, "full_name": "other/native"}}, "run_identity_unconfirmed"),
        ("run", {"head_sha": "f" * 40}, "run_identity_unconfirmed"),
        ("run", {"name": "Other workflow"}, "run_identity_unconfirmed"),
        ("job", {"run_attempt": 1}, "job_identity_or_time_unconfirmed"),
        ("job", {"head_sha": "f" * 40}, "job_identity_or_time_unconfirmed"),
        ("job", {"workflow_name": "Other workflow"}, "job_identity_or_time_unconfirmed"),
        ("job", {"name": "Other job"}, "job_not_found"),
        ("artifact", {"head_sha": "f" * 40}, "artifact_identity_unconfirmed"),
        ("artifact", {"id": 11}, "artifact_identity_unconfirmed"),
        ("artifact", {"repository_id": 21}, "artifact_identity_unconfirmed"),
        ("check", {"head_sha": "f" * 40}, "job_check_identity_unconfirmed"),
    )
    for area, override, reason in mismatches:
        github = _Github()
        github.mode = "check" if area == "check" else "report"
        github.overrides[area] = override
        evidence = await _observe(github, _suite())
        assert (evidence.source, evidence.counts, evidence.job_seconds) == ("unknown", None, None), (area, override)
        assert reason in evidence.limitations
        assert github.downloads == []

    for location in (
        "https://storage.example.invalid/archive.zip",
        "http://synthetic.blob.core.windows.net/results/archive.zip?fixture=synthetic",
    ):
        github = _Github()
        github.storage = location
        unsafe = await _observe(github, _suite())
        assert unsafe.source == "unknown"
        assert "report_unavailable" in unsafe.limitations
        assert not github.downloads

    github = _Github()
    github.duplicate_source = True
    suite = _suite(source_globs=["tests/*.cpp"], detector="regex", source_regex=r"^TEST_F\(")
    static = await _observe(github, suite, with_run=False)
    assert static.source == "source"
    assert static.counts == SuiteCounts(2)
    assert static.run_id is None and static.job_seconds is None
    assert github.requests.count(f"{_PREFIX}/git/blobs/{_BLOB}") == 1

    no_definitions = await _observe(github, suite.model_copy(update={"source_regex": "^NOT_A_TEST"}), with_run=False)
    assert no_definitions.source == "source" and no_definitions.counts == SuiteCounts(0)
    for glob in ("missing/*.cpp", "tests/alias.cpp"):
        source_unknown = await _observe(github, suite.model_copy(update={"source_globs": [glob]}), with_run=False)
        assert (source_unknown.source, source_unknown.counts) == ("unknown", None)
        assert source_unknown.limitations == ("source_glob_unmatched",)
