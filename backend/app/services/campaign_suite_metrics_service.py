"""Collect comparable test growth evidence for a new frozen campaign snapshot."""

from __future__ import annotations

import asyncio
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from itertools import zip_longest
from statistics import median
from typing import Literal

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError

from app.models.repository_test_suites import RepositoryTestSuite, RepositoryTestSuites
from app.models.schemas import FactoryDeliveryPolicy
from app.services.github_app_auth_service import GithubAppAuthError, github_app_auth_service
from app.services.github_check_observation import ACTIONS_APP_ID
from app.services.github_client import GithubClient, GithubClientResponseError
from app.services.repository_test_evidence import RepositoryTestEvidence, observe_repository_test_evidence


CountUnit = Literal["test_cases", "test_definitions"]
CountSource = Literal["report", "check_output", "source"]
_UNITS = ("test_cases", "test_definitions")
_SHA = re.compile(r"[0-9a-f]{40}")
_BRANCH = re.compile(r"[A-Za-z0-9_.\-/]{1,255}")
_READ_ERRORS = (GithubClientResponseError, GithubAppAuthError, httpx.HTTPError, TimeoutError)
_SUITES = TypeAdapter(RepositoryTestSuites)
_DAY = timedelta(days=1)
_MAX_DAYS = 90
_MAX_PULLS = 300
_MAX_RUNS = 600
_MAX_HISTORY_PAGES = 30
_MAX_RUNS_PER_ANCHOR = 3
_CONCURRENT_READS = 6
_CONCURRENT_SOURCE_READS = 2
_SUITE_HISTORY_RUN_SECONDS = 40


class SuiteCount(BaseModel):
    value: int
    unit: CountUnit
    source: CountSource
    sha: str


class RuntimeSummary(BaseModel):
    median_seconds: float | None = None
    p85_seconds: float | None = None
    n: int = 0
    unknown: int = 0


class SuiteGrowth(BaseModel):
    name: str
    workflow: str
    job: str
    required: bool
    start: SuiteCount | None = None
    end: SuiteCount | None = None
    change: int | None = None
    change_percent: float | None = None
    first_two_days: RuntimeSummary
    last_two_days: RuntimeSummary


class SizeTotal(BaseModel):
    unit: CountUnit
    value: int | None
    known_suites: int
    expected_suites: int


class GrowthTotal(BaseModel):
    unit: CountUnit
    start: int | None
    end: int | None
    change: int | None
    change_percent: float | None
    known_suites: int
    expected_suites: int


class PullGrowth(BaseModel):
    url: str
    merge_sha: str
    previous_base_sha: str
    net_tests: int
    changed_lines: int | None


class PullGrowthSummary(BaseModel):
    unit: CountUnit
    bands: dict[str, int] | None
    median: float | None
    top: list[PullGrowth]
    net_tests_per_100_lines: float | None
    known_pulls: int
    expected_pulls: int
    pulls_with_changed_lines: int


class SlowestSuite(BaseModel):
    repository: str
    suite: str
    median_seconds: float
    n: int


class SuiteDay(BaseModel):
    date: date
    size: list[SizeTotal]
    suite_counts: dict[str, SuiteCount | None] | None = None
    slowest_required_suite: SlowestSuite | None = None
    known_required_suites: int
    expected_required_suites: int


class RepositoryGrowth(BaseModel):
    repository: str
    branch: str | None = None
    start_sha: str | None = None
    end_sha: str | None = None
    suites: list[SuiteGrowth] = []
    size: list[GrowthTotal] = []
    pulls: list[PullGrowthSummary] = []
    daily: list[SuiteDay] = []
    unknown_reasons: list[str] = []


class CampaignSuiteGrowth(BaseModel):
    repositories: list[RepositoryGrowth]
    size: list[GrowthTotal]
    pulls: list[PullGrowthSummary]
    daily: list[SuiteDay]
    expected_repositories: int
    repositories_with_counts: int
    unknown_merge_attribution: int
    unknown_reasons: list[str]


@dataclass(frozen=True)
class _Commit:
    sha: str
    at: datetime
    parents: tuple[str, ...]


@dataclass(frozen=True)
class _Pull:
    number: int
    branch: str
    merge_sha: str
    base_sha: str | None
    commits: int | None
    changed_lines: int | None
    merged_at: datetime


@dataclass(frozen=True)
class _Run:
    id: int
    attempt: int
    sha: str
    created: datetime
    workflow: str
    workflow_path: str
    push: bool = True
    job_id: int | None = None
    check_run_id: int | None = None


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _sha(value) -> str | None:
    return value if isinstance(value, str) and _SHA.fullmatch(value) else None


def _time(value) -> datetime | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(UTC).replace(tzinfo=None) if stamp.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _positive(value) -> bool:
    return type(value) is int and 0 < value < 2**63


def _branch(value) -> str | None:
    if not isinstance(value, str) or not _BRANCH.fullmatch(value) or value == "HEAD" or value.startswith("refs/"):
        return None
    return value if all(part and not part.startswith(".") and not part.endswith((".", ".lock"))
                        and ".." not in part for part in value.split("/")) else None


async def _read_pull(client, repository, number, began, end, token) -> _Pull | None:
    pull = await client.read_test_evidence_object(f"/repos/{repository}/pulls/{number}", token=token)
    at = _time(pull.get("merged_at"))
    base = _object(pull.get("base"))
    repo = _object(base.get("repo"))
    branch, merge = _branch(base.get("ref")), _sha(pull.get("merge_commit_sha"))
    if (pull.get("number") != number or pull.get("merged") is not True or at is None or not began <= at <= end
            or str(repo.get("full_name", "")).casefold() != repository.casefold() or branch is None or merge is None):
        return None
    adds, deletes = pull.get("additions"), pull.get("deletions")
    changed = adds + deletes if all(type(v) is int and v >= 0 for v in (adds, deletes)) else None
    commits = pull.get("commits")
    return _Pull(number, branch, merge, _sha(base.get("sha")), commits if _positive(commits) else None, changed, at)


def _parse_commit(item: dict) -> _Commit | None:
    sha = _sha(item.get("sha"))
    at = _time(_object(_object(item.get("commit")).get("committer")).get("date"))
    raw_parents = item.get("parents")
    if sha is None or at is None or not isinstance(raw_parents, list):
        return None
    parents = tuple(_sha(_object(parent).get("sha")) for parent in raw_parents)
    if None in parents or sha in parents or len(set(parents)) != len(parents):
        return None
    return _Commit(sha, at, parents)


async def _first_parent_history(client, owner, repo, branch, began, token, *, merge_times=None) -> list[_Commit]:
    ref = await client.get_ref(owner, repo, branch, token=token)
    obj = _object(_object(ref).get("object"))
    cursor = _sha(obj.get("sha"))
    if not cursor or _object(ref).get("ref") != f"refs/heads/{branch}" or obj.get("type") != "commit":
        return []
    history: list[_Commit] = []
    visited: set[str] = set()
    deadline = asyncio.get_running_loop().time() + 22
    for _ in range(_MAX_HISTORY_PAGES):
        try:
            async with asyncio.timeout_at(deadline):
                page = await client.read_suite_commit_page(owner, repo, cursor, token=token)
        except _READ_ERRORS:
            break
        commits = {commit.sha: commit for item in page if (commit := _parse_commit(item)) is not None}
        if cursor not in commits or len(commits) != len(page):
            break
        while cursor in commits and cursor not in visited:
            commit = commits[cursor]
            observed_merge = (merge_times or {}).get(cursor)
            if observed_merge is not None:
                commit = _Commit(commit.sha, observed_merge, commit.parents)
            if history and commit.at > history[-1].at:
                # Skewed times cannot establish which side of a cutoff the missing history belongs to.
                return history if history[-1].at <= began else []
            history.append(commit)
            visited.add(cursor)
            if not commit.parents or commit.at < began:
                return history
            cursor = commit.parents[0]
        if cursor in visited:
            break
    return history


def _anchor(history: list[_Commit], cutoff: datetime) -> _Commit | None:
    return next((commit for commit in history if commit.at <= cutoff), None)


def _previous_base(pull: _Pull, history: dict[str, _Commit], end: datetime) -> str | None:
    commit = history.get(pull.merge_sha)
    if not commit or commit.at > end or not commit.parents:
        return None
    first = commit.parents[0]
    # A multi-commit rebase can put another PR commit immediately before the final commit.
    if len(commit.parents) == 1 and pull.commits != 1 and pull.base_sha != first:
        return None
    return first


def _utc_query(at: datetime) -> str:
    return at.replace(tzinfo=UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


async def _push_runs(client, repository, branch, start, end, workflows, token) -> tuple[list[_Run], bool]:
    results: dict[int, _Run] = {}
    complete = True
    total = None
    for page in range(1, 11):
        try:
            listing = await client.read_test_evidence_object(
                f"/repos/{repository}/actions/runs", token=token,
                params={"branch": branch, "event": "push", "status": "completed",
                        "created": f"{_utc_query(start)}..{_utc_query(end)}", "per_page": 100, "page": page},
            )
        except _READ_ERRORS:
            return list(results.values()), False
        rows, count = listing.get("workflow_runs"), listing.get("total_count")
        if (not isinstance(rows, list) or type(count) is not int or count < 0 or len(rows) > 100
                or total is not None and count != total or len(rows) != min(100, max(0, count - (page - 1) * 100))):
            return list(results.values()), False
        total = count
        for raw in rows:
            run = _object(raw)
            if run.get("name") not in workflows:
                continue
            identity, attempt = run.get("id"), run.get("run_attempt")
            at, sha = _time(run.get("created_at")), _sha(run.get("head_sha"))
            path = run.get("path")
            if (not _positive(identity) or not _positive(attempt) or at is None or not start <= at <= end
                    or sha is None or run.get("event") != "push" or run.get("head_branch") != branch
                    or run.get("status") != "completed" or not isinstance(path, str) or not path
                    or str(_object(run.get("repository")).get("full_name", "")).casefold() != repository.casefold()):
                complete = False
                continue
            if identity in results:
                complete = False
            else:
                results[identity] = _Run(identity, attempt, sha, at, run["name"], path.split("@", 1)[0])
        if page * 100 >= count:
            return list(results.values()), complete and count < 1000
    return list(results.values()), False


async def _pull_run(client, repository, check, token) -> _Run | None:
    check_id = check.check_run_id
    if not (_positive(check_id) and _positive(check.run_attempt) and _sha(check.head_sha) and check.started_at
            and check.workflow_path):
        return None
    data = await client.read_test_evidence_object(f"/repos/{repository}/check-runs/{check_id}", token=token)
    app = _object(data.get("app"))
    if (data.get("id") != check_id or data.get("head_sha") != check.head_sha or data.get("name") != check.check_name
            or data.get("status") != "completed" or app.get("id") != ACTIONS_APP_ID or app.get("slug") != "github-actions"):
        return None
    url = re.fullmatch(rf"https://github\.com/{re.escape(repository)}/actions/runs/([1-9][0-9]{{0,18}})/job/([1-9][0-9]{{0,18}})",
                       str(data.get("details_url", "")), re.IGNORECASE)
    if not url:
        return None
    run_id, job_id = int(url[1]), int(url[2])
    if not (_positive(run_id) and _positive(job_id)):
        return None
    return _Run(run_id, check.run_attempt, check.head_sha, check.started_at, check.workflow_name, check.workflow_path,
                push=False, job_id=job_id, check_run_id=check_id)


def _count(evidence: RepositoryTestEvidence | None) -> SuiteCount | None:
    if evidence is None or evidence.counts is None or evidence.source == "unknown":
        return None
    return SuiteCount(value=evidence.counts.tests, unit="test_definitions" if evidence.source == "source" else "test_cases",
                      source=evidence.source, sha=evidence.head_sha)


def _runtime(observations, start: datetime, end: datetime, *, end_exclusive: bool = False) -> RuntimeSummary:
    times, unknown = [], 0
    for run, evidence in observations:
        at = evidence.job_started_at if evidence else None
        at = at.astimezone(UTC).replace(tzinfo=None) if at else run.created
        if not start <= at <= end or end_exclusive and at == end:
            continue
        if evidence is None or evidence.counts is None or evidence.source not in {"report", "check_output"}:
            unknown += 1
        elif evidence.counts.tests > 0 and evidence.job_seconds is not None:
            times.append(evidence.job_seconds)
    times.sort()
    return RuntimeSummary(median_seconds=median(times) if times else None,
                          p85_seconds=times[math.ceil(len(times) * .85) - 1] if times else None,
                          n=len(times), unknown=unknown)


def _growth_totals(suites: list[SuiteGrowth]) -> list[GrowthTotal]:
    results = []
    for unit in _UNITS:
        pairs = [(s.start.value, s.end.value) for s in suites if s.start and s.end and s.start.unit == s.end.unit == unit]
        start = sum(p[0] for p in pairs) if pairs else None
        end = sum(p[1] for p in pairs) if pairs else None
        change = end - start if pairs else None
        results.append(GrowthTotal(unit=unit, start=start, end=end, change=change,
                                   change_percent=100 * change / start if start else None,
                                   known_suites=len(pairs), expected_suites=len(suites)))
    return results


def _size_totals(counts: list[SuiteCount | None]) -> list[SizeTotal]:
    totals = []
    for unit in _UNITS:
        values = [count.value for count in counts if count and count.unit == unit]
        totals.append(SizeTotal(unit=unit, value=sum(values) if values else None, known_suites=len(values),
                                expected_suites=len(counts)))
    return totals


def _pull_summary(values: dict[CountUnit, list[PullGrowth]], total: int) -> list[PullGrowthSummary]:
    result = []
    for unit in _UNITS:
        pulls = values.get(unit, [])
        bands = dict.fromkeys(("below 0", "0", "1–5", "6–20", "over 20"), 0)
        for pull in pulls:
            count = pull.net_tests
            if count < 0:
                band = "below 0"
            elif count == 0:
                band = "0"
            elif count <= 5:
                band = "1–5"
            elif count <= 20:
                band = "6–20"
            else:
                band = "over 20"
            bands[band] += 1
        rated = [pull for pull in pulls if pull.changed_lines is not None]
        lines = sum(pull.changed_lines for pull in rated)
        result.append(PullGrowthSummary(
            unit=unit, bands=bands if pulls else None, median=median(pull.net_tests for pull in pulls) if pulls else None,
            top=sorted((pull for pull in pulls if pull.net_tests > 0), key=lambda p: (-p.net_tests, p.url))[:5],
            net_tests_per_100_lines=100 * sum(p.net_tests for p in rated) / lines if lines else None,
            known_pulls=len(pulls), expected_pulls=total, pulls_with_changed_lines=len(rated),
        ))
    return result


@dataclass
class _RepositoryResult:
    row: RepositoryGrowth
    pulls: dict[CountUnit, list[PullGrowth]]
    expected_pulls: int


async def _repository_token(scope) -> str | None:
    if scope.github_auth_mode != "app":
        return None
    if scope.github_app_installation_id is None:
        raise GithubClientResponseError("Campaign suite evidence requires a repository installation")
    return await github_app_auth_service.mint_repository_token(
        scope.github_app_installation_id, scope.repo_owner, scope.repo_name, purpose="campaign_suite_evidence",
    )


async def _target_branch(client, scope, pulls: list[_Pull], token) -> str | None:
    branches = {pull.branch for pull in pulls}
    if branches:
        return next(iter(branches)) if len(branches) == 1 else None
    base = scope.base_ref
    if base == "origin/HEAD":
        repository = await client.get_repository(scope.repo_owner, scope.repo_name, token=token)
        if str(repository.get("full_name", "")).casefold() != f"{scope.repo_owner}/{scope.repo_name}".casefold():
            return None
        return _branch(repository.get("default_branch"))
    return _branch(base.removeprefix("origin/"))


def _read_windows(began: datetime, end: datetime, days: list[date]) -> list[tuple[datetime, datetime]]:
    # Reserve listings for the start baseline and both timing windows before daily history.
    windows = [(began - 2 * _DAY, began), (max(began, end - 2 * _DAY), end), (began, min(end, began + 2 * _DAY))]
    for day in days[::3]:
        start = datetime.combine(day, time.min)
        windows.append((max(began, start), min(end, start + 3 * _DAY)))
    return list(dict.fromkeys(windows))


async def _observe_run(client, scope, suite: RepositoryTestSuite, run: _Run, end, token) -> RepositoryTestEvidence | None:
    runtime_suite = suite.model_copy(update={"detector": None, "source_globs": [], "source_regex": None})
    min_attempt = max(0, run.attempt - (3 if run.push else 1))
    for attempt in range(run.attempt, min_attempt, -1):
        evidence = await observe_repository_test_evidence(
            client, scope.repo_owner, scope.repo_name, runtime_suite, run.sha, token=token,
            run_id=run.id, run_attempt=attempt,
        )
        if not run.push and (evidence.job_id != run.job_id or evidence.check_run_id != run.check_run_id):
            return None
        completed = evidence.job_completed_at
        if completed is None or completed.astimezone(UTC).replace(tzinfo=None) <= end:
            return evidence
    return None


async def _require_bound(function, semaphore, *args):
    async with semaphore:
        try:
            async with asyncio.timeout(45):
                return await function(*args)
        except _READ_ERRORS:
            return None


async def _observe_with_budget(observations, seconds):
    tasks = [asyncio.create_task(observation) for observation in observations]
    if not tasks:
        return [], True
    try:
        done, pending = await asyncio.wait(tasks, timeout=seconds)
        return [task.result() if task in done else None for task in tasks], not pending
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _interleave(*groups):
    return [entry for group in zip_longest(*groups) for entry in group if entry is not None]


async def _observe_suite_batch(batches, observe, seconds):
    # Give each suite its next read before one suite can queue its entire history.
    ordered = _interleave(*([(name, item) for item in items] for name, items in batches.items()))
    remaining = iter(enumerate(ordered))
    values = [None] * len(ordered)

    async def read_next():
        for index, (name, item) in remaining:
            values[index] = await observe(name, item)

    workers = min(len(ordered), _CONCURRENT_READS)
    _, complete = await _observe_with_budget((read_next() for _ in range(workers)), seconds)
    results = defaultdict(list)
    for (name, item), value in zip(ordered, values, strict=True):
        results[name].append((item, value))
    return results, complete


def _prioritize_windows(items, key, began, first_end, last_start):
    by_time = sorted(items, key=key)
    first = [item for item in by_time if began <= key(item)[0] < first_end]
    last = [item for item in reversed(by_time) if key(item)[0] >= last_start]
    priority = {key(item): item for item in _interleave(last, first)}
    return [*priority.values(), *(item for item in by_time if key(item) not in priority)]


def _anchor_runs(pool, start_sha, end_sha, began, end):
    newest = sorted((run for run in pool if run.push), key=lambda run: (run.created, run.id), reverse=True)
    first = [run for run in newest if run.sha == start_sha and run.created <= began][:_MAX_RUNS_PER_ANCHOR]
    last = [run for run in newest if run.sha == end_sha and run.created <= end][:_MAX_RUNS_PER_ANCHOR]
    return list(dict.fromkeys(_interleave(last, first)))


def _measured_counts(observations) -> dict[str, list[tuple[datetime, SuiteCount]]]:
    results = defaultdict(list)
    for run, evidence in observations:
        count = _count(evidence)
        if run.push and count is not None and count.unit == "test_cases" and evidence.job_completed_at is not None:
            at = evidence.job_completed_at.astimezone(UTC).replace(tzinfo=None)
            results[count.sha].append((at, count))
    for entries in results.values():
        # Prefer attributable reports when more than one completed observation exists at a commit.
        entries.sort(key=lambda item: (item[1].source == "report", item[0]), reverse=True)
    return results


def _report_at(measured, sha: str | None, limit: datetime) -> SuiteCount | None:
    return next((count for at, count in measured.get(sha, []) if at <= limit), None)


def _count_pair(measured, source, before: str | None, after: str | None, start, end):
    initial, final = _report_at(measured, before, start), _report_at(measured, after, end)
    if initial is not None and final is not None:
        return initial, final
    static_initial, static_final = source.get(before), source.get(after)
    if static_initial is not None and static_final is not None:
        return static_initial, static_final
    return initial or static_initial, final or static_final


async def _read_history_counts(read, name, shas, counts, seconds):
    try:
        async with asyncio.timeout(seconds):
            for sha in shas:
                counts[sha] = await read(name, sha)
    except TimeoutError:
        return False
    return True


def _empty_repository(repository, expected_pulls, reason) -> _RepositoryResult:
    return _RepositoryResult(RepositoryGrowth(repository=repository, unknown_reasons=[reason],
                                              pulls=_pull_summary({}, expected_pulls)), {}, expected_pulls)


async def _measure_repository(client, scope, repository, numbers, checks, began, end, days, semaphore,
                              source_semaphore) -> _RepositoryResult:
    try:
        suites = _SUITES.validate_python(scope.test_suites or [])
        policy = FactoryDeliveryPolicy.model_validate(scope.delivery_policy or {})
    except ValidationError:
        return _empty_repository(repository, len(numbers), "suite_configuration_unreadable")
    if not suites:
        return _empty_repository(repository, len(numbers), "suites_not_configured")
    token = await _repository_token(scope)
    observed_pulls, _ = await _observe_with_budget((
        _require_bound(_read_pull, semaphore, client, repository, number, began, end, token)
        for number in numbers[:_MAX_PULLS]
    ), 25)
    known_pulls = [pull for pull in observed_pulls if pull is not None]
    available = len(known_pulls) == len(numbers)
    branch = await _target_branch(client, scope, known_pulls, token) if known_pulls or not numbers else None
    merge_multiplicity = Counter(pull.merge_sha for pull in known_pulls)
    merge_times = {pull.merge_sha: pull.merged_at for pull in known_pulls if merge_multiplicity[pull.merge_sha] == 1}
    history = await _first_parent_history(client, scope.repo_owner, scope.repo_name, branch, began, token,
                                          merge_times=merge_times) if branch else []
    start_commit, end_commit = _anchor(history, began), _anchor(history, end)
    start_sha, end_sha = (start_commit.sha if start_commit else None), (end_commit.sha if end_commit else None)
    row = RepositoryGrowth(repository=repository, branch=branch, start_sha=start_sha, end_sha=end_sha)
    if not available:
        row.unknown_reasons.append("merged_pull_evidence_incomplete")
    if not start_sha or not end_sha:
        row.unknown_reasons.append("historical_base_anchor_unknown")
    commits = {commit.sha: commit for commit in history}
    pairs = [(pull, previous) for pull in known_pulls if merge_multiplicity[pull.merge_sha] == 1
             and (previous := _previous_base(pull, commits, end)) is not None]
    if len(pairs) != len(known_pulls):
        row.unknown_reasons.append("previous_merge_base_unknown")

    runs_by_id = {}
    ambiguous_runs = set()
    run_coverage = branch is not None and end_sha is not None
    workflows = {suite.workflow for suite in suites}
    if run_coverage:
        windows, listings_complete = await _observe_with_budget((
            _require_bound(_push_runs, semaphore, client, repository, branch, first, last, workflows, token)
            for first, last in _read_windows(began, end, days)
        ), 35)
        if not listings_complete:
            row.unknown_reasons.append("push_run_discovery_time_limit")
        for found in windows:
            if found is None:
                run_coverage = False
                continue
            runs, complete = found
            run_coverage = run_coverage and complete
            for run in runs:
                if run.sha in commits and commits[run.sha].at <= run.created:
                    existing = runs_by_id.get(run.id)
                    if existing is not None and run != existing:
                        ambiguous_runs.add(run.id)
                        run_coverage = False
                    runs_by_id[run.id] = run
                elif run.created >= began:
                    run_coverage = False
        for identity in ambiguous_runs:
            runs_by_id.pop(identity, None)
    if not run_coverage:
        row.unknown_reasons.append("push_run_discovery_incomplete")

    required_jobs = {check.name for check in policy.required_checks if check.app_slug == "github-actions"}
    day_limits = {day: min(end, datetime.combine(day + _DAY, time.min) - timedelta(microseconds=1)) for day in days}
    day_anchors = {day: anchor.sha if (anchor := _anchor(history, limit)) is not None else None
                   for day, limit in day_limits.items()}
    day_counts: dict[date, dict[str, SuiteCount | None]] = defaultdict(dict)
    day_times: dict[date, list[SlowestSuite]] = defaultdict(list)
    pull_counts: dict[int, list[tuple[CountUnit, int]]] = defaultdict(list)
    first_end = min(end, began + 2 * _DAY)
    last_start = max(began, end - 2 * _DAY)
    suite_checks = defaultdict(list)
    for check in checks:
        if check.app_id == ACTIONS_APP_ID and check.app_slug == "github-actions":
            suite_checks[check.workflow_name, check.check_name].append(check)
    check_batches = {}
    for suite in suites:
        matched = _prioritize_windows(suite_checks[suite.workflow, suite.job],
                                      lambda check: (check.started_at or datetime.min, check.check_run_id),
                                      began, first_end, last_start)
        if len(matched) > _MAX_RUNS:
            row.unknown_reasons.append("pull_run_discovery_count_limit")
        check_batches[suite.name] = matched[:_MAX_RUNS]

    async def link_check(_name, check):
        return await _require_bound(_pull_run, semaphore, client, repository, check, token)

    linked, link_complete = await _observe_suite_batch(check_batches, link_check, 22)
    if not link_complete:
        row.unknown_reasons.append("pull_run_discovery_time_limit")
    if "pull_run_discovery_count_limit" in row.unknown_reasons or any(
        run is None for batch in linked.values() for _, run in batch
    ):
        row.unknown_reasons.append("pull_run_discovery_incomplete")

    anchors, history_runs = {}, {}
    for suite in suites:
        candidates = [run for run in runs_by_id.values() if run.workflow == suite.workflow]
        candidates.extend(run for _, run in linked[suite.name] if run is not None)
        unique = {}
        for run in candidates:
            previous = unique.get(run.id)
            # A push already verifies the exact job by workflow and job name. Deduplicate a tracked copy.
            if previous is None or run.attempt > previous.attempt:
                unique[run.id] = run
        pool = list(unique.values())
        if len({run.workflow_path for run in pool}) > 1:
            row.unknown_reasons.append("workflow_name_ambiguous")
            pool = []
        headline = _anchor_runs(pool, start_sha, end_sha, began, end)
        headline_ids = {run.id for run in headline}
        remaining_runs = _prioritize_windows((run for run in pool if run.id not in headline_ids),
                                             lambda run: (run.created, run.id), began, first_end, last_start)
        if len(pool) > _MAX_RUNS:
            row.unknown_reasons.append("suite_run_observation_limit")
        anchors[suite.name] = headline
        history_runs[suite.name] = remaining_runs[:_MAX_RUNS - len(headline)]

    by_name = {suite.name: suite for suite in suites}
    source_names = {suite.name for suite in suites if suite.detector and suite.source_globs}
    source_cache = {name: {} for name in source_names}

    async def read_run(name, run):
        return await _require_bound(_observe_run, semaphore, client, scope, by_name[name], run, end, token)

    async def read_source(name, sha):
        # A static count can read several blobs at once within the existing evidence reader.
        async with source_semaphore, semaphore:
            evidence = await observe_repository_test_evidence(
                client, scope.repo_owner, scope.repo_name, by_name[name], sha, token=token,
                source_cache=source_cache[name],
            )
        return _count(evidence)

    # Reserve time for both headlines across all suites before opening either history queue.
    anchor_observations, anchors_complete = await _observe_suite_batch(anchors, read_run, 42)
    if not anchors_complete:
        row.unknown_reasons.append("suite_run_anchor_observation_limit")
    anchor_sources = {}
    for suite in suites:
        name = suite.name
        if name not in source_names:
            continue
        measured = _measured_counts(anchor_observations[name])
        if not (_report_at(measured, start_sha, began) and _report_at(measured, end_sha, end)):
            anchor_sources[name] = list(dict.fromkeys(sha for sha in (end_sha, start_sha) if sha is not None))
    sources, anchor_sources_complete = await _observe_suite_batch(anchor_sources, read_source, 58)
    if not anchor_sources_complete:
        row.unknown_reasons.append("suite_source_anchor_observation_limit")

    history_observations, history_complete = await _observe_suite_batch(history_runs, read_run,
                                                                        _SUITE_HISTORY_RUN_SECONDS)
    if not history_complete:
        row.unknown_reasons.append("suite_run_history_observation_limit")
    observations_by_suite = {name: anchor_observations[name] + history_observations[name] for name in by_name}
    measured_by_suite = {name: _measured_counts(observations) for name, observations in observations_by_suite.items()}
    fallback_by_suite = {name: dict(sources[name]) for name in by_name}
    changes = [(start_sha, end_sha, began), *((previous, pull.merge_sha, end) for pull, previous in pairs)]
    source_history = []
    for suite in suites:
        name = suite.name
        if name not in source_names:
            continue
        measured, fallback = measured_by_suite[name], fallback_by_suite[name]
        static = {sha for left, right, at in changes
                  if not (_report_at(measured, left, at) and _report_at(measured, right, end))
                  for sha in (left, right) if sha is not None}
        static.update(sha for day, sha in day_anchors.items()
                      if sha is not None and _report_at(measured, sha, day_limits[day]) is None)
        remaining = static.difference(fallback)
        ordered = dict.fromkeys(sha for sha in day_anchors.values() if sha in remaining)
        ordered.update(dict.fromkeys(sorted(remaining)))
        source_history.append(_read_history_counts(read_source, name, ordered, fallback, 24))
    if not all(await asyncio.gather(*source_history)):
        row.unknown_reasons.append("suite_source_observation_limit")

    for suite in suites:
        name = suite.name
        observations = observations_by_suite[name]
        measured, fallback = measured_by_suite[name], fallback_by_suite[name]
        start, finish = _count_pair(measured, fallback, start_sha, end_sha, began, end)
        delta = finish.value - start.value if start and finish and start.unit == finish.unit else None
        required = suite.job in required_jobs
        row.suites.append(SuiteGrowth(
            name=suite.name, workflow=suite.workflow, job=suite.job, required=required, start=start, end=finish,
            change=delta, change_percent=100 * delta / start.value if delta is not None and start.value else None,
            first_two_days=_runtime(observations, began, first_end, end_exclusive=first_end < end),
            last_two_days=_runtime(observations, last_start, end),
        ))
        if delta is None:
            row.unknown_reasons.append("comparable_suite_counts_missing")
        for pull, previous in pairs:
            left, right = _count_pair(measured, fallback, previous, pull.merge_sha, end, end)
            if left and right and left.unit == right.unit:
                pull_counts[pull.number].append((left.unit, right.value - left.value))
        for day, sha in day_anchors.items():
            limit = day_limits[day]
            day_counts[day][suite.name] = _report_at(measured, sha, limit) or fallback.get(sha)
            if required:
                runtime = _runtime(observations, max(began, datetime.combine(day, time.min)), limit)
                if runtime.median_seconds is not None:
                    day_times[day].append(SlowestSuite(repository=repository, suite=suite.name,
                                                       median_seconds=runtime.median_seconds, n=runtime.n))

    values = defaultdict(list)
    for pull, previous in pairs:
        counts = pull_counts[pull.number]
        if len(counts) != len(suites) or len({unit for unit, _ in counts}) != 1:
            row.unknown_reasons.append("comparable_pull_counts_missing")
            continue
        values[counts[0][0]].append(PullGrowth(url=f"https://github.com/{repository}/pull/{pull.number}",
                                              merge_sha=pull.merge_sha, previous_base_sha=previous,
                                              net_tests=sum(count for _, count in counts), changed_lines=pull.changed_lines))
    row.size = _growth_totals(row.suites)
    row.pulls = _pull_summary(values, len(numbers))
    row.daily = [SuiteDay(date=day, size=_size_totals(list(day_counts[day].values())), suite_counts=day_counts[day],
                          slowest_required_suite=max(day_times[day], key=lambda s: s.median_seconds, default=None),
                          known_required_suites=len(day_times[day]),
                          expected_required_suites=sum(suite.required for suite in row.suites)) for day in days]
    row.unknown_reasons = sorted(set(row.unknown_reasons))
    return _RepositoryResult(row, values, len(numbers))


async def _observe_repository(client, scope, repository, numbers, checks, began, end, days, semaphore,
                              source_semaphore) -> _RepositoryResult:
    try:
        async with asyncio.timeout(285), client.test_evidence_session() as reader:
            return await _measure_repository(reader, scope, repository, numbers, checks, began, end, days, semaphore,
                                             source_semaphore)
    except _READ_ERRORS:
        return _empty_repository(repository, len(numbers), "repository_suite_evidence_unavailable")


def _combine_days(rows: list[RepositoryGrowth], days: list[date]) -> list[SuiteDay]:
    collected: dict[date, list[SuiteDay]] = defaultdict(list)
    for row in rows:
        for day in row.daily:
            collected[day.date].append(day)
    result = []
    for day in days:
        entries = collected[day]
        totals = []
        for unit in _UNITS:
            parts = [size for entry in entries for size in entry.size if size.unit == unit]
            known = [size.value for size in parts if size.value is not None]
            totals.append(SizeTotal(unit=unit, value=sum(known) if known else None,
                                    known_suites=sum(size.known_suites for size in parts),
                                    expected_suites=sum(size.expected_suites for size in parts)))
        result.append(SuiteDay(
            date=day, size=totals, known_required_suites=sum(entry.known_required_suites for entry in entries),
            expected_required_suites=sum(entry.expected_required_suites for entry in entries),
            slowest_required_suite=max((entry.slowest_required_suite for entry in entries if entry.slowest_required_suite),
                                       key=lambda suite: suite.median_seconds, default=None),
        ))
    return result


async def collect_campaign_suite_growth(
    client: GithubClient, repositories: list[str], scopes_by_repo: dict, merges: dict[tuple[str, int], tuple[str, datetime]],
    checks, unknown_merges: int, began: datetime, end: datetime, *, membership_complete: bool,
) -> CampaignSuiteGrowth:
    dates = max(0, (end.date() - began.date()).days + 1)
    days = [began.date() + index * _DAY for index in range(min(dates, _MAX_DAYS))]
    reasons = []
    if dates > _MAX_DAYS:
        reasons.append("daily_observation_limit")
    if not membership_complete:
        reasons.append("campaign_membership_incomplete")
    if end < began:
        reasons.append("campaign_cutoff_precedes_start")
    all_pulls = defaultdict(list)
    for (repo, number), (_, at) in merges.items():
        if _positive(number) and began <= at <= end:
            all_pulls[repo].append(number)
    all_checks = defaultdict(list)
    for check in checks:
        all_checks[check.repository.casefold()].append(check)
    semaphore = asyncio.Semaphore(_CONCURRENT_READS)
    source_semaphore = asyncio.Semaphore(_CONCURRENT_SOURCE_READS)
    repo_limit = asyncio.Semaphore(2)
    plan = []
    for repository in repositories:
        scopes = scopes_by_repo.get(repository.casefold(), [])
        pulls = sorted(all_pulls[repository.casefold()])
        plan.append((repository, scopes, pulls))

    async def observe(repository, scopes, pulls):
        if end < began:
            return _empty_repository(repository, len(pulls), "campaign_cutoff_precedes_start")
        if len(scopes) != 1:
            return _empty_repository(repository, len(pulls), "repository_scope_unknown")
        if not scopes[0].test_suites:
            return _empty_repository(repository, len(pulls), "suites_not_configured")
        async with repo_limit:
            return await _observe_repository(client, scopes[0], repository, pulls, all_checks[repository.casefold()],
                                             began, end, days, semaphore, source_semaphore)

    observed, _ = await _observe_with_budget((observe(*entry) for entry in plan), 300)
    results = [result or _empty_repository(repo, len(pulls), "campaign_observation_limit")
               for (repo, _, pulls), result in zip(plan, observed, strict=True)]
    rows = [result.row for result in results]
    values = {unit: [pull for result in results for pull in result.pulls.get(unit, [])] for unit in _UNITS}
    size = _growth_totals([suite for row in rows for suite in row.suites])
    n = sum(any(total.known_suites for total in row.size) for row in rows)
    if n < len(rows):
        reasons.append("repository_suite_counts_incomplete")
    return CampaignSuiteGrowth(
        repositories=rows, size=size, pulls=_pull_summary(values, unknown_merges + sum(r.expected_pulls for r in results)),
        daily=_combine_days(rows, days), expected_repositories=len(rows), repositories_with_counts=n,
        unknown_merge_attribution=unknown_merges, unknown_reasons=reasons,
    )
