"""Exercise the journey manifest through its CLI and the Playwright reporter boundary."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci" / "e2e_shard_identities.py"
PROOF_STEP_NAME = "Prove that every active journey ran exactly once"
COMMAND = ["--no-install", "playwright", "test", "--list", "--grep", "@active", "--reporter=json"]


def report(
    *entries: tuple[str, tuple[str, ...], str, tuple[str, ...]], executions: tuple[str, ...] | None = None,
) -> dict:
    suites = []
    for file, groups, title, projects in entries:
        spec = {"id": f"{file}:{title}", "file": file, "title": title,
                "tests": [{"projectId": project} for project in projects]}
        if executions is not None:
            for project in spec["tests"]:
                project.update({
                    "expectedStatus": "passed",
                    "status": "expected",
                    "results": [{"status": outcome, "retry": retry, "workerIndex": 0}
                                for retry, outcome in enumerate(executions)],
                })
        suite = {"specs": [spec]}
        for group in reversed(groups):
            suite = {"specs": [], "suites": [{"title": group, **suite}]}
        suites.append({"title": file, **suite})
    return {"suites": suites, "errors": []}


A = ("e2e/a.spec.ts", ("Outer", "Inner"), "opens @active", ("browser-a",))
B = ("e2e/b.spec.ts", ("Outer", "Inner"), "opens @active", ("browser-a",))
C = ("e2e/a.spec.ts", ("Outer", "Inner"), "opens @active", ("browser-b",))
D = ("e2e/a.spec.ts", ("Outer › Inner",), "opens @active", ("browser-a",))
FLAKY = ("e2e/known.spec.ts", (), "known journey @active", ("browser-a",))
SIGNATURE = "TimeoutError: operation did not respond"
REGISTRATION = {"test_id": FLAKY[2], "failure_signature": SIGNATURE, "issue": 1304, "expires_on": "9999-12-31"}
STACK = "Error: fixture\n    at run (example.spec.ts:8:10)"


def failing_report(message=SIGNATURE, *, outcome="failed", entry=FLAKY, extra_errors=False, worker=0,
                   body_step="failed", step_message=None, stack=STACK, step_stack=STACK):
    data = report(entry, executions=(outcome,))
    test = data["suites"][0]["specs"][0]["tests"][0]
    test["status"] = "unexpected"
    error = {"message": message, "stack": stack}
    result = test["results"][0]
    result.update(error=error, errors=[error, error] if extra_errors else [error], workerIndex=worker)
    if body_step is not None:
        step = {"title": "journey action"}
        if body_step == "failed":
            step["error"] = {"message": message if step_message is None else step_message, "stack": step_stack}
        result["steps"] = [step]
    return data


def phase_record(entry=FLAKY):
    return {"id": f"{entry[0]}:{entry[2]}", "title": entry[2], "worker": 0, "retry": 0}


def _prepare_collection(tmp_path, monkeypatch):
    fake = tmp_path / "npx"
    fake.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

fixtures = Path(os.environ["JOURNEY_TEST_FIXTURES"])
with (fixtures / "calls").open("a") as calls:
    calls.write(json.dumps([str(Path.cwd()), *sys.argv[1:]]) + "\\n")
key = sys.argv[-1].removeprefix("--shard=") if sys.argv[-1].startswith("--shard=") else "full"
response = json.loads((fixtures / "reports.json").read_text())[key]
if response is False:
    sys.exit(2)
if response is not None:
    output = response if isinstance(response, str) else json.dumps(response)
    Path(os.environ["PLAYWRIGHT_JSON_OUTPUT_FILE"]).write_text(output)
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setenv("JOURNEY_TEST_FIXTURES", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    output = tmp_path / "manifest.json"

    def run(full, first, second, *, artifacts=None, registry=None):
        (tmp_path / "reports.json").write_text(
            json.dumps({"full": full, "1/2": first, "2/2": second}), encoding="utf-8",
        )
        command = [sys.executable, str(SCRIPT), "--shards", "2", "--output", str(output)]
        if artifacts is not None:
            command += ["--artifacts", str(artifacts)]
        if registry is not None:
            registry_path = tmp_path / "known-flakes.json"
            registry_path.write_text(json.dumps(registry), encoding="utf-8")
            command += ["--registry", str(registry_path)]
        return subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=False)

    return run, output, tmp_path / "calls"


@pytest.fixture
def collect(tmp_path, monkeypatch):
    return _prepare_collection(tmp_path, monkeypatch)


@pytest.mark.invariant
def test_cli_proves_and_writes_a_deterministic_partition(collect):
    run, output, calls = collect
    both_projects = (*A[:3], (C[3][0], A[3][0]))
    result = run(report(D, B, both_projects), report(C, B), report(D, A))
    assert result.returncode == 0, result.stderr
    first_output = output.read_text(encoding="utf-8")
    assert json.loads(first_output) == {
        "version": 1,
        "journeys": [
            ["browser-a", A[0], "Outer", "Inner", A[2]],
            ["browser-a", A[0], "Outer › Inner", A[2]],
            ["browser-a", B[0], "Outer", "Inner", B[2]],
            ["browser-b", C[0], "Outer", "Inner", C[2]],
        ],
        "shards": {
            "1/2": [["browser-a", B[0], "Outer", "Inner", B[2]], ["browser-b", C[0], "Outer", "Inner", C[2]]],
            "2/2": [["browser-a", A[0], "Outer", "Inner", A[2]], ["browser-a", A[0], "Outer › Inner", A[2]]],
        },
    }
    frontend = str(ROOT / "frontend")
    assert [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()] == [
        [frontend, *COMMAND],
        [frontend, *COMMAND, "--shard=1/2"],
        [frontend, *COMMAND, "--shard=2/2"],
    ]
    assert run(report(both_projects, B, D), report(B, C), report(A, D)).returncode == 0
    assert output.read_text(encoding="utf-8") == first_output


@pytest.mark.invariant
def test_cli_rejects_unproved_partitions(tmp_path_factory, monkeypatch):
    cases = [
        (report(A, B), report(A), report(A), ("missing", "duplicate")),
        (report(A, B), report(A), report(C), ("missing", "unexpected")),
        (report(A, A), report(A), report(A), ("collision",)),
        (report(), report(A), report(B), ("full collection is empty",)),
        (report(A, B), report(A), report(), ("shard 2/2 collection is empty",)),
        (report(A, B), report(A), {"suites": [], "errors": [{}]}, ("reported collection errors",)),
        (report(A, B), report(A), {"suites": [{"specs": [None]}], "errors": []}, ("invalid Playwright report",)),
        (report(A, B), report(A), "{broken JSON", ("invalid Playwright report",)),
        (report(A, B), report(A), None, ("could not read the Playwright report",)),
        (report(A, B), report(A), False, ("exited with status 2",)),
    ]
    for full, first, second, messages in cases:
        tmp_path = tmp_path_factory.mktemp("e2e-shard")
        with monkeypatch.context() as patch:
            run, output, _ = _prepare_collection(tmp_path, patch)
            output.write_text("previous manifest\n", encoding="utf-8")
            result = run(full, first, second)
            assert result.returncode != 0
            assert all(message in result.stderr for message in messages), result.stderr
            assert output.read_text(encoding="utf-8") == "previous manifest\n"


def artifact(root: Path, shard: int, attempt: int, result, *, exit_status="0", phases=()) -> None:
    folder = root / f"e2e-journeys-{shard}-attempt-{attempt}"
    folder.mkdir(parents=True)
    if result is not None:
        payload = result if isinstance(result, str) else json.dumps(result)
        (folder / "results.json").write_text(payload, encoding="utf-8")
    if exit_status is not None:
        (folder / "playwright-exit.txt").write_text(f"{exit_status}\n", encoding="utf-8")
    if phases is not None:
        (folder / "journey-phases.json").write_text(json.dumps({"version": 1, "failures": list(phases)}), encoding="utf-8")


@pytest.mark.invariant
def test_registry_tolerates_only_a_proven_matching_failure(tmp_path_factory, monkeypatch):
    cases = [
        (failing_report(), "1", REGISTRATION, 0),
        (failing_report("\x1b[31m" + SIGNATURE + "\x1b[39m", step_message=SIGNATURE), "1", REGISTRATION, 0),
        (failing_report(SIGNATURE + " (different condition)"), "1", REGISTRATION, 1),
        (failing_report(body_step=None), "1", REGISTRATION, 1),
        (failing_report(body_step="passed"), "1", REGISTRATION, 1),
        (failing_report(step_message="TimeoutError: different"), "1",
         REGISTRATION | {"failure_signature": "TimeoutError: .*"}, 1),
        (failing_report(step_stack="Error: fixture\n    at afterEach (example.spec.ts:12:5)"), "1", REGISTRATION, 1),
        (failing_report(stack="", step_stack=""), "1", REGISTRATION, 1),
        (failing_report(outcome="timedOut", body_step="passed"), "1", REGISTRATION, 1),
        (failing_report(outcome="timedOut"), "1", REGISTRATION, 1),
        (failing_report(), "1", REGISTRATION | {"test_id": "different journey @active"}, 1),
        (failing_report(), "1", REGISTRATION | {"expires_on": "2000-01-01"}, 1),
        (failing_report(outcome="interrupted"), "1", REGISTRATION, 1),
        (failing_report(extra_errors=True), "1", REGISTRATION, 1),
        (failing_report(worker=-1), "1", REGISTRATION, 1),
        (failing_report() | {"errors": [{"message": "Run error"}]}, "1", REGISTRATION, 1),
        (failing_report(), "0", REGISTRATION, 1),
        (failing_report(), None, REGISTRATION, 1),
        (report(FLAKY, executions=("passed",)), "1", REGISTRATION, 1),
    ]
    for result, exit_status, registration, expected in cases:
        tmp_path = tmp_path_factory.mktemp("e2e-shard")
        with monkeypatch.context() as patch:
            run, _, _ = _prepare_collection(tmp_path, patch)
            artifacts = tmp_path / "artifacts"
            artifact(artifacts, 1, 1, result, exit_status=exit_status, phases=[phase_record()])
            artifact(artifacts, 2, 1, report(B, executions=("passed",)))
            checked = run(report(FLAKY, B), report(FLAKY), report(B), artifacts=artifacts, registry=[registration])
            assert checked.returncode == expected, checked.stderr
            if expected == 0:
                assert "registered failures: 1" in checked.stdout


@pytest.mark.invariant
def test_matching_error_text_and_stack_require_exact_phase_evidence(tmp_path_factory, monkeypatch):
    phase_cases = [
        None, [], [phase_record() | {"id": "different"}], [phase_record() | {"worker": 1}],
        [phase_record() | {"retry": 1}], [phase_record(), phase_record()],
    ]
    for phases in phase_cases:
        tmp_path = tmp_path_factory.mktemp("e2e-shard")
        with monkeypatch.context() as patch:
            run, _, _ = _prepare_collection(tmp_path, patch)
            artifacts = tmp_path / "artifacts"
            artifact(artifacts, 1, 1, failing_report(), exit_status="1", phases=phases)
            artifact(artifacts, 2, 1, report(B, executions=("passed",)))
            checked = run(report(FLAKY, B), report(FLAKY), report(B), artifacts=artifacts, registry=[REGISTRATION])
            assert checked.returncode == 1


@pytest.mark.invariant
def test_a_registry_title_cannot_match_two_active_journeys(collect, tmp_path):
    run, _, _ = collect
    duplicate_title = ("e2e/other.spec.ts", (), FLAKY[2], ("browser-a",))
    artifacts = tmp_path / "artifacts"
    artifact(artifacts, 1, 1, failing_report(), exit_status="1", phases=[phase_record()])
    artifact(artifacts, 2, 1, report(duplicate_title, executions=("passed",)))
    checked = run(report(FLAKY, duplicate_title), report(FLAKY), report(duplicate_title),
                  artifacts=artifacts, registry=[REGISTRATION])
    assert checked.returncode == 1
    assert "expected one passing execution or registered failure" in checked.stderr


@pytest.mark.invariant
def test_runtime_proof_selects_latest_attempt_per_shard(collect, tmp_path):
    run, output, _ = collect
    artifacts = tmp_path / "artifacts"
    artifact(artifacts, 1, 9, report(A, executions=("failed",)))
    artifact(artifacts, 1, 10, report(A, executions=("passed",)))
    artifact(artifacts, 2, 1, report(B, executions=("passed",)))
    result = run(report(A, B), report(A), report(B), artifacts=artifacts)
    assert result.returncode == 0, result.stderr
    assert "2 active journeys" in result.stdout
    assert output.is_file()


@pytest.mark.invariant
def test_runtime_proof_rejects_latest_invalid_shard(tmp_path_factory, monkeypatch):
    cases = [
        (report(), "missing"),
        (report(A, B, executions=("passed",)), "duplicate"),
        (report(C, executions=("passed",)), "unexpected"),
        (report(B, executions=("skipped",)), "one passing execution"),
        (report(B, executions=("failed", "passed")), "one passing execution"),
        (report(B, executions=()), "one passing execution"),
        (report(B, executions=("failed",)), "one passing execution"),
        ({"suites": [], "errors": [{}]}, "reported errors"),
        ("{broken JSON", "invalid Playwright report"),
        (None, "could not read the Playwright report"),
    ]
    for last_report, message in cases:
        tmp_path = tmp_path_factory.mktemp("e2e-shard")
        with monkeypatch.context() as patch:
            run, output, _ = _prepare_collection(tmp_path, patch)
            artifacts = tmp_path / "artifacts"
            artifact(artifacts, 1, 1, report(A, executions=("passed",)))
            artifact(artifacts, 2, 1, report(B, executions=("passed",)))
            artifact(artifacts, 2, 2, last_report)
            output.write_text("previous manifest\n", encoding="utf-8")
            result = run(report(A, B), report(A), report(B), artifacts=artifacts)
            assert result.returncode != 0
            assert message in result.stderr, result.stderr
            assert output.read_text(encoding="utf-8") == "previous manifest\n"


@pytest.mark.invariant
def test_runtime_proof_rejects_incomplete_artifacts_and_misplaced_journeys(collect, tmp_path):
    run, _, _ = collect
    artifacts = tmp_path / "artifacts"
    artifact(artifacts, 1, 1, report(B, executions=("passed",)))
    missing = run(report(A, B), report(A), report(B), artifacts=artifacts)
    assert missing.returncode != 0
    assert "missing artifact for shard 2" in missing.stderr
    artifact(artifacts, 2, 1, report(A, executions=("passed",)))
    misplaced = run(report(A, B), report(A), report(B), artifacts=artifacts)
    assert misplaced.returncode != 0
    assert "does not match the planned shard" in misplaced.stderr


@pytest.mark.invariant
def test_workflow_uses_the_same_shard_count_and_attempt_artifacts():
    jobs = yaml.safe_load((ROOT / ".github/workflows/e2e.yml").read_text(encoding="utf-8"))["jobs"]
    shards = jobs["e2e-shards"]
    gate = jobs["e2e"]
    assert shards["strategy"] == {"fail-fast": False, "matrix": {"shard": [1, 2, 3, 4]}}
    assert shards["if"] == "needs.e2e-scope.outputs.run_suites == 'true'"
    run = next(step["run"] for step in shards["steps"] if step.get("name") == "Run the active journeys for this shard")
    assert "--shard=${{ matrix.shard }}/${{ strategy.job-total }}" in run
    assert "--registry ../.workflow-ci/.github/known-flakes.json" in run
    assert 'list,html,json,$GITHUB_WORKSPACE/.workflow-ci/scripts/ci/playwright_journey_phase.cjs' in run
    tooling = next(step for step in shards["steps"] if step.get("name") == "Check out the workflow's gate tooling")
    assert tooling["with"]["ref"] == "${{ github.workflow_sha }}"
    assert tooling["with"]["persist-credentials"] is False
    upload = next(step for step in shards["steps"] if step.get("name") == "Upload the journey report")
    assert upload["with"]["name"] == "e2e-journeys-${{ matrix.shard }}-attempt-${{ github.run_attempt }}"
    assert upload["with"]["if-no-files-found"] == "error"
    assert "always()" in upload["if"] and "frontend/test-results/playwright-exit.txt" in upload["with"]["path"]
    assert "frontend/test-results/journey-phases.json" in upload["with"]["path"]
    download = next(step for step in gate["steps"] if step.get("uses", "").startswith("actions/download-artifact@"))
    assert download["with"]["pattern"] == "e2e-journeys-*-attempt-*"
    assert download["with"]["merge-multiple"] is False
    steps = gate["steps"]
    proof = next(step for step in steps if step.get("name") == PROOF_STEP_NAME)
    registry = next(step for step in steps if step.get("name") == "Validate the known-flakes registry")
    for step in steps[steps.index(registry) + 1:]:
        assert step["if"] == "needs.e2e-scope.outputs.run_suites == 'true'"
    assert "--shards 4" in proof["run"] and '--artifacts "$RUNNER_TEMP/e2e-journey-artifacts"' in proof["run"]
    assert "--registry .workflow-ci/.github/known-flakes.json" in proof["run"]
    feature_check = next(step for step in steps if step.get("name") == "Validate the end-to-end feature map")
    manifest = '"$RUNNER_TEMP/e2e-manifest.json"'
    assert steps.index(proof) < steps.index(feature_check)
    assert f"--output {manifest}" in proof["run"]
    assert feature_check["working-directory"] == "candidate"
    assert f"node ../.workflow-ci/scripts/ci/check_e2e_feature_map.mjs frontend {manifest}" in feature_check["run"]


def _prepare_producer_workflow(tmp_path):
    # Keep the actual workflow shell and checker, and supply deterministic inputs at the Playwright CLI boundary.
    root = tmp_path / "frontend"
    root.mkdir()
    tools = tmp_path / ".workflow-ci" / "scripts" / "ci"
    tools.mkdir(parents=True)
    for file in (SCRIPT, SCRIPT.with_name("known_flakes.py")):
        shutil.copyfile(file, tools / file.name)
    registry = tmp_path / ".workflow-ci/.github/known-flakes.json"
    registry.parent.mkdir()
    registry.write_text(json.dumps([REGISTRATION]), encoding="utf-8")
    (tmp_path / "reports.json").write_text(json.dumps({
        "full": report(FLAKY, B), "1/2": report(FLAKY), "2/2": report(B),
    }), encoding="utf-8")
    jobs = yaml.safe_load((ROOT / ".github/workflows/e2e.yml").read_text(encoding="utf-8"))["jobs"]
    run = next(step["run"] for step in jobs["e2e-shards"]["steps"]
               if step.get("name") == "Run the active journeys for this shard")
    run = run.replace("${{ matrix.shard }}", "1").replace("${{ strategy.job-total }}", "2")

    def produce(data, status, *, phases=None):
        fixture = tmp_path / "producer-report.json"
        fixture.write_text(json.dumps(data), encoding="utf-8")
        fixture_phases = tmp_path / "producer-phases.json"
        if phases is None:
            phases = [phase_record()] if status == 1 else []
        fixture_phases.write_text(json.dumps({"version": 1, "failures": phases}), encoding="utf-8")
        stub = (
            'npm() { mkdir -p test-results; cp "$TEST_PLAYWRIGHT_REPORT" test-results/results.json; '
            'cp "$TEST_PLAYWRIGHT_PHASES" test-results/journey-phases.json; return "$TEST_PLAYWRIGHT_EXIT"; }\n'
        )
        result = subprocess.run(
            ["bash", "-e", "-c", stub + run], cwd=root,
            env={**os.environ, "TEST_PLAYWRIGHT_REPORT": str(fixture), "TEST_PLAYWRIGHT_PHASES": str(fixture_phases),
                 "TEST_PLAYWRIGHT_EXIT": str(status)},
            capture_output=True, text=True, check=False,
        )
        recorded = (root / "test-results/playwright-exit.txt").read_text(encoding="utf-8").strip()
        return result, recorded

    return produce


@pytest.fixture
def producer_workflow(collect, tmp_path):
    return _prepare_producer_workflow(tmp_path)


@pytest.mark.invariant
def test_producer_job_stays_red_for_untolerated_failures(tmp_path_factory, monkeypatch):
    cases = [
        (failing_report(), 1, 0),
        (failing_report(body_step=None), 1, 1),
        (failing_report(body_step="passed"), 1, 1),
        (failing_report(outcome="timedOut", body_step="passed"), 1, 1),
        (failing_report(SIGNATURE + " (different condition)"), 1, 1),
        (failing_report() | {"errors": [{"message": "Worker launch failed"}]}, 1, 1),
        (failing_report(), 130, 130),
    ]
    for data, exit_status, expected in cases:
        tmp_path = tmp_path_factory.mktemp("e2e-shard")
        with monkeypatch.context() as patch:
            _prepare_collection(tmp_path, patch)
            produce = _prepare_producer_workflow(tmp_path)
            result, recorded = produce(data, exit_status)
            assert recorded == str(exit_status)
            assert result.returncode == expected, result.stderr


@pytest.mark.invariant
def test_producer_rejects_same_error_without_body_phase_evidence(producer_workflow):
    result, recorded = producer_workflow(failing_report(), 1, phases=[])
    assert recorded == "1"
    assert result.returncode == 1 and "registered failure" in result.stderr


@pytest.mark.invariant
def test_phase_reporter_records_only_confirmed_body_failures(tmp_path):
    reporter = ROOT / "scripts/ci/playwright_journey_phase.cjs"
    output = tmp_path / "journey-phases.json"
    program = """
const Reporter = require(process.argv[1])
const reporter = new Reporter()
const step = (category, title, options = {}) => ({category, title, duration: 2, steps: [], ...options})
const before = step('hook', 'Before Hooks')
const after = step('hook', 'After Hooks')
const error = {message: 'same failure'}
const body = step('test.step', 'read', {error})
const records = [
  ['body', [before, body, after]],
  ['cleanup', [before, body, {...after, error}]],
  ['fixture', [before, body, {...after, steps: [step('fixture', 'teardown', {error})]}]],
  ['unfinished', [before, body, {...after, duration: -1}]],
  ['out of order', [before, after, body]],
  ['no boundary', [body, after]],
]
for (const [id, steps] of records) {
  reporter.onTestEnd({id, title: id}, {status: 'failed', steps, retry: 0, workerIndex: 1})
}
reporter.onEnd()
"""
    subprocess.run(["node", "-e", program, str(reporter)], check=True,
                   env={**os.environ, "E2E_JOURNEY_PHASES": str(output)}, timeout=30)
    assert json.loads(output.read_text(encoding="utf-8")) == {
        "version": 1, "failures": [{"id": "body", "title": "body", "retry": 0, "worker": 1}],
    }


@pytest.mark.invariant
def test_a_registered_failure_cannot_cover_incomplete_shard_execution(producer_workflow, tmp_path):
    (tmp_path / "reports.json").write_text(json.dumps({
        "full": report(FLAKY, A, B), "1/2": report(FLAKY, A), "2/2": report(B),
    }), encoding="utf-8")
    result, _ = producer_workflow(failing_report(), 1)
    assert result.returncode == 1
    assert "missing from shards" in result.stderr


@pytest.mark.invariant
def test_failed_jobs_rerun_can_replace_an_untolerated_shard(collect, producer_workflow, tmp_path):
    run, _, _ = collect
    artifacts = tmp_path / "artifacts"
    artifact(artifacts, 2, 1, report(B, executions=("passed",)))
    mismatch = failing_report("Different error")
    attempts = [(mismatch, 1, 1), (mismatch, 1, 1), (report(FLAKY, executions=("passed",)), 0, 0)]
    for attempt, (data, status, expected) in enumerate(attempts, start=1):
        producer, recorded = producer_workflow(data, status)
        assert producer.returncode == expected, producer.stderr
        artifact(artifacts, 1, attempt, data, exit_status=recorded, phases=[phase_record()] if status else [])
        gate = run(report(FLAKY, B), report(FLAKY), report(B), artifacts=artifacts, registry=[REGISTRATION])
        assert gate.returncode == expected, gate.stderr
        if expected == 0:
            assert f"e2e-journeys-1-attempt-{attempt}" in gate.stdout


@pytest.mark.invariant
def test_required_workflow_gate_rejects_failed_shards():
    cases = [
        ("success", "true", "success", True),
        ("success", "true", "failure", False),
        ("success", "true", "cancelled", False),
        ("success", "true", "skipped", False),
        ("success", "false", "skipped", True),
        ("success", "false", "failure", False),
        ("failure", "false", "skipped", False),
        ("success", "", "skipped", False),
    ]
    for scope_result, run_suites, shard_result, success in cases:
        workflow = yaml.safe_load((ROOT / ".github/workflows/e2e.yml").read_text(encoding="utf-8"))
        gate = workflow["jobs"]["e2e"]
        assert gate["name"] == "e2e"
        assert gate["needs"] == ["e2e-scope", "e2e-shards"]
        assert gate["if"] == "always()"
        step = gate["steps"][0]
        assert step["env"] == {
            "SCOPE_RESULT": "${{ needs.e2e-scope.result }}",
            "RUN_SUITES": "${{ needs.e2e-scope.outputs.run_suites }}",
            "SHARDS_RESULT": "${{ needs.e2e-shards.result }}",
        }
        result = subprocess.run(
            ["bash", "-e", "-c", step["run"]],
            env={**os.environ, "SCOPE_RESULT": scope_result, "RUN_SUITES": run_suites, "SHARDS_RESULT": shard_result},
            capture_output=True, text=True, check=False,
        )
        assert (result.returncode == 0) is success, result.stderr


@pytest.mark.invariant
def test_workflow_gate_uses_its_checker_on_an_older_candidate_branch(collect, tmp_path, monkeypatch):
    _, _, calls = collect
    fixture = tmp_path / "fixture-repo"
    fixture.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(fixture), *args], text=True, capture_output=True, check=True,
        ).stdout

    git("init", "-b", "workflow")
    git("config", "user.name", "Workflow fixture")
    git("config", "user.email", "fixture@example.invalid")
    checker = fixture / "scripts/ci/e2e_shard_identities.py"
    checker.parent.mkdir(parents=True)
    checker.write_text(
        "import argparse\np=argparse.ArgumentParser()\np.add_argument('--shards')\n"
        "p.add_argument('--output')\np.parse_args()\n",
        encoding="utf-8",
    )
    (fixture / "frontend").mkdir()
    (fixture / "frontend/journeys.txt").write_text("before branch\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "Legacy checker")
    git("switch", "-c", "candidate")
    (fixture / "frontend/journeys.txt").write_text("candidate journeys\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "Older candidate journeys")
    git("switch", "workflow")
    checker.write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    (fixture / "frontend/workflow-only.txt").write_text("workflow-only journey\n", encoding="utf-8")
    yml = fixture / ".github/workflows/e2e.yml"
    yml.parent.mkdir(parents=True)
    yml.write_text((ROOT / ".github/workflows/e2e.yml").read_text(encoding="utf-8"), encoding="utf-8")
    validator = fixture / "scripts/ci/known_flakes.py"
    validator.write_text((ROOT / "scripts/ci/known_flakes.py").read_text(encoding="utf-8"), encoding="utf-8")
    (fixture / ".github/known-flakes.json").write_text("[]", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "Workflow and checker update")
    git("merge", "--no-ff", "--no-edit", "candidate")

    jobs = yaml.safe_load(git("show", "workflow:.github/workflows/e2e.yml"))["jobs"]
    gate = jobs["e2e"]
    checkouts = [step["with"] for step in gate["steps"] if step.get("uses", "").startswith("actions/checkout@")]
    assert [x["ref"] for x in checkouts] == [
        "${{ github.event.pull_request.head.sha || github.sha }}", "${{ github.workflow_sha }}",
    ]
    candidate, tooling = (tmp_path / x["path"] for x in checkouts)
    git("clone", "--branch", "candidate", str(fixture), str(candidate))
    git("clone", "--branch", "workflow", "--no-checkout", str(fixture), str(tooling))
    git("-C", str(tooling), "sparse-checkout", "set", *checkouts[1]["sparse-checkout"].splitlines())
    git("-C", str(tooling), "checkout", "workflow")
    assert (candidate / "frontend/journeys.txt").read_text(encoding="utf-8") == "candidate journeys\n"
    assert not (candidate / "frontend/workflow-only.txt").exists()
    assert git("show", "workflow:frontend/workflow-only.txt") == "workflow-only journey\n"
    assert not (tooling / "frontend").exists()
    assert not (candidate / ".github/known-flakes.json").exists()
    validation = next(step for step in gate["steps"] if step.get("name") == "Validate the known-flakes registry")

    def check_registry():
        return subprocess.run(
            ["bash", "-eu", "-c", validation["run"]], cwd=tmp_path, text=True, capture_output=True, check=False,
        )

    registry_check = check_registry()
    assert registry_check.returncode == 0, registry_check.stderr
    old = subprocess.run(
        [sys.executable, str(candidate / checker.relative_to(fixture)), "--artifacts", "reports"],
        text=True, capture_output=True, check=False,
    )
    assert old.returncode != 0 and "unrecognized arguments: --artifacts" in old.stderr

    expected = {"full": report(A, B, C, D)}
    runner_temp = tmp_path / "runner-temp"
    for shard, entry in enumerate((A, B, C, D), start=1):
        expected[f"{shard}/4"] = report(entry)
        artifact(runner_temp / "e2e-journey-artifacts", shard, 1, report(entry, executions=("passed",)))
    (tmp_path / "reports.json").write_text(json.dumps(expected), encoding="utf-8")
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    proof = next(step for step in gate["steps"] if step.get("name") == PROOF_STEP_NAME)
    result = subprocess.run(
        ["bash", "-eu", "-c", proof["run"]], cwd=tmp_path,
        text=True, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Proved the execution of 4 active journeys" in result.stdout
    assert (runner_temp / "e2e-manifest.json").is_file()
    assert {json.loads(line)[0] for line in calls.read_text(encoding="utf-8").splitlines()} == {
        str(candidate / "frontend"),
    }

    git("switch", "-c", "registry-edit")
    registry = fixture / ".github/known-flakes.json"
    registry.write_text(json.dumps([{
        "test_id": "an active journey", "failure_signature": "TimeoutError",
        "issue": 123, "expires_on": "2000-01-01",
    }]), encoding="utf-8")
    git("add", str(registry))
    git("commit", "-m", "Candidate edits the registry")
    git("switch", "workflow")
    git("merge", "--no-ff", "--no-edit", "registry-edit")
    git("-C", str(tooling), "pull", "--ff-only", "origin", "workflow")
    edited_registry = check_registry()
    assert edited_registry.returncode == 1
    assert "an active journey" in edited_registry.stderr and "issue #123" in edited_registry.stderr


@pytest.mark.invariant
def test_required_gates_keep_their_names_and_source_contract():
    def job(workflow, key):
        return yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8"))["jobs"][key]

    def refs(gate):
        return [s["with"]["ref"] for s in gate["steps"] if s.get("uses", "").startswith("actions/checkout@")]

    workflow_sha = "${{ github.workflow_sha }}"
    backend = job("backend-tests.yml", "backend-gate")
    assert backend["name"] == "Full backend regression tests"
    assert refs(backend) == ["${{ github.event.pull_request.head.sha || github.sha }}", workflow_sha]
    backend_commands = {s.get("name"): s for s in backend["steps"]}
    assert backend_commands["Detect a non-product-only change"]["run"] == "python3 .workflow-ci/scripts/ci/docs_only.py"
    assert backend_commands["Collect the full backend suite"]["working-directory"] == "candidate/backend"
    assert ".workflow-ci/scripts/ci/backend_shard_identities.py" in backend_commands[
        "Prove that the shards ran every test exactly once"
    ]["run"]

    python = job("factory-checks.yml", "python")
    assert python["name"] == "Changed Python undefined names"
    assert refs(python) == ["${{ github.event.pull_request.head.sha }}", workflow_sha]
    python_check = next(step for step in python["steps"] if step.get("name") == "Check changed Python files")
    assert python_check["run"] == 'python ../.workflow-ci/scripts/factory-static-check.py --base "$ACCEPTED_BASE"'
    assert python_check["working-directory"] == "candidate"
    assert job("factory-checks.yml", "old_names")["name"] == "Rename old-name guard"

    product = job("product-ci.yml", "gate")
    assert product["name"] == "Product CI gate"
    assert refs(product) == []
    assert refs(job("e2e.yml", "e2e-scope")) == [workflow_sha]
