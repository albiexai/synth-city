"""The backend workflow runs shards behind a gate that keeps the required check name (#1013)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "backend-tests.yml"
REQUIRED = "Full backend regression tests"


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _jobs() -> dict:
    return _workflow()["jobs"]


def _gate() -> dict:
    gates = [job for job in _jobs().values() if job.get("name") == REQUIRED]
    assert len(gates) == 1, "exactly one job carries the required check name"
    return gates[0]


def _steps_text(job: dict) -> str:
    return "\n".join(str(step.get("run", "")) + str(step.get("with", "")) for step in job["steps"])


@pytest.mark.invariant
def test_the_shard_matrix_lists_every_shard_and_matches_the_count_the_commands_use():
    workflow = _workflow()
    count = int(workflow["env"]["BACKEND_SHARDS"])
    shard_job = _jobs()["backend"]
    assert shard_job["strategy"]["matrix"]["shard"] == list(range(1, count + 1))
    assert shard_job["strategy"]["fail-fast"] is False
    assert shard_job["name"] == f"Backend shard ${{{{ matrix.shard }}}} of {count}"
    shard_text = _steps_text(shard_job)
    assert "--of ${{ env.BACKEND_SHARDS }}" in shard_text and "--shard ${{ matrix.shard }}" in shard_text
    assert "--shards ${{ env.BACKEND_SHARDS }}" in _steps_text(_gate())


@pytest.mark.invariant
def test_only_the_gate_carries_the_required_name_and_the_shards_are_not_required():
    jobs = _jobs()
    names = [job.get("name") for job in jobs.values()]
    assert names.count(REQUIRED) == 1
    assert jobs["backend"]["name"] != REQUIRED
    assert _gate() == jobs["backend-gate"]


@pytest.mark.invariant
def test_the_gate_depends_on_the_shards_runs_always_and_fails_first_on_a_bad_shard_result():
    gate = _gate()
    assert gate["needs"] == ["backend-scope", "backend"]
    assert "always()" in gate["if"]
    first = gate["steps"][0]
    assert "needs.backend.result" in str(first["env"]) and "exit 1" in first["run"]


def _first_step_exit_code(result: str) -> int:
    run = _gate()["steps"][0]["run"]
    return subprocess.run(["bash", "-e", "-c", run], env={**os.environ, "SHARDS_RESULT": result}).returncode


@pytest.mark.invariant
def test_the_gate_cannot_pass_on_a_failed_cancelled_or_skipped_shard():
    assert _first_step_exit_code("success") == 0
    for result in ("failure", "cancelled", "skipped", ""):
        assert _first_step_exit_code(result) != 0, result


@pytest.mark.invariant
def test_the_gate_proves_the_partition_and_keeps_the_fixtures_check():
    text = _steps_text(_gate())
    assert "scripts/ci/backend_shard_identities.py" in text
    assert "--registry .workflow-ci/.github/known-flakes.json" in text
    assert "--collect-only" in text and "--ignore=tests/test_cc_bridge_real_sudo.py" in text
    downloads = [step for step in _gate()["steps"] if step.get("uses", "").startswith("actions/download-artifact@")]
    assert len(downloads) == 1 and downloads[0]["with"] == {
        "pattern": "backend-test-timings-*-attempt-*",
        "path": "shard-artifacts",
        "merge-multiple": False,
    }
    assert "scripts/factory-fixtures.py --check" in text
    names = [step.get("name", "") for step in _gate()["steps"]]
    assert names.index("Prove that the shards ran every test exactly once") < names.index("Check the active factory fixtures")


@pytest.mark.invariant
def test_each_shard_collects_then_runs_with_the_identity_plugin_and_keeps_its_artifact():
    shard = _jobs()["backend"]
    text = _steps_text(shard)
    assert text.index("--collect-only") < text.index("-p tests.ci_shard_identity")
    assert "--identity-out=backend-shard-${{ matrix.shard }}-executed.jsonl" in text
    assert "--registry ../.workflow-ci/.github/known-flakes.json" in text
    tooling = next(step for step in shard["steps"] if step.get("name") == "Check out the workflow's gate tooling")
    assert tooling["with"]["ref"] == "${{ github.workflow_sha }}"
    assert tooling["with"]["persist-credentials"] is False
    uploads = [step for step in shard["steps"] if str(step.get("uses", "")).startswith("actions/upload-artifact@")]
    assert len(uploads) == 1
    assert uploads[0]["with"]["name"] == "backend-test-timings-${{ matrix.shard }}-attempt-${{ github.run_attempt }}"
    assert uploads[0]["with"]["if-no-files-found"] == "error"
    for kind in ("collected.txt", "executed.jsonl", "pytest-exit.txt"):
        assert f"backend-shard-${{{{ matrix.shard }}}}-{kind}" in uploads[0]["with"]["path"]
    assert (ROOT / "backend" / "tests" / "ci_shard_identity.py").is_file()


def _shard_run():
    return next(step for step in _jobs()["backend"]["steps"] if step.get("name") == "Run this shard of the backend suite")


@pytest.mark.invariant
def test_shard_records_the_real_exit_and_stops_on_pytest_harness_failure(tmp_path):
    step = _shard_run()
    assert not step.get("continue-on-error", False)
    run = step["run"].replace("${{ matrix.shard }}", "1")
    (tmp_path / "backend-shard-files.txt").write_text("tests/test_example.py\n", encoding="utf-8")
    for code in (0, 1, 2, 3, 4, 5, 6, 139):
        stub = f'python() {{ if [ "$1" = "-m" ]; then return {code}; fi; return 0; }}\n'
        result = subprocess.run(["bash", "-e", "-c", stub + run], cwd=tmp_path)
        assert result.returncode == (0 if code <= 1 else code)
        assert (tmp_path / "backend-shard-1-pytest-exit.txt").read_text(encoding="utf-8") == f"{code}\n"
    # The workflow comes from the merge, the packages from the pull request head. A head without pytest-xdist
    # must still run, on one process (#2781).
    for has_xdist, flags in ((0, True), (1, False)):
        stub = (f'python() {{ if [ "$1" = "-c" ]; then return {has_xdist}; fi; '
                'if [ "$1" = "-m" ]; then echo "$@" > args.txt; fi; return 0; }\n')
        subprocess.run(["bash", "-e", "-c", stub + run], cwd=tmp_path, check=True)
        assert ("-n 4 --dist loadfile" in (tmp_path / "args.txt").read_text(encoding="utf-8")) is flags


def _prepare_local_shard_workflow(tmp_path):
    backend = tmp_path / "backend"
    backend.mkdir()
    workflow = tmp_path / ".workflow-ci"
    tools = workflow / "scripts/ci"
    tools.mkdir(parents=True)
    for script in ("known_flakes.py", "backend_shard_identities.py"):
        shutil.copyfile(ROOT / "scripts/ci" / script, tools / script)
    registry = workflow / ".github/known-flakes.json"
    registry.parent.mkdir()
    node_id = "test_example.py::test_operation"
    registry.write_text(json.dumps([{
        "test_id": node_id,
        "failure_signature": "TimeoutError: operation did not respond",
        "issue": 1303,
        "expires_on": "9999-12-31",
    }]), encoding="utf-8")
    (backend / "test_example.py").write_text(
        "import os\n"
        "import pytest\n"
        "@pytest.fixture\n"
        "def scenario():\n"
        "    case = os.environ['SHARD_TEST_CASE']\n"
        "    if case == 'fixture':\n"
        "        raise TimeoutError('operation did not respond')\n"
        "    return case\n"
        "def test_operation(scenario):\n"
        "    if scenario == 'crash':\n"
        "        os._exit(1)\n"
        "    if scenario.startswith('registered'):\n"
        "        raise TimeoutError('operation did not respond')\n"
        "    if scenario == 'unmatched':\n"
        "        raise TimeoutError('operation did not respond (different)')\n",
        encoding="utf-8",
    )
    # A run guard, as in the test tree: it only sets the exit status (#2781).
    (backend / "conftest.py").write_text(
        "import os\n"
        "def pytest_sessionfinish(session):\n"
        "    case = os.environ['SHARD_TEST_CASE']\n"
        "    worker = hasattr(session.config, 'workerinput')\n"
        "    if (('guard in the failed worker' in case and worker and session.testsfailed)\n"
        "            or ('guard in another worker' in case and worker and not session.testsfailed)\n"
        "            or 'guard in one process' in case):\n"
        "        session.exitstatus = 1\n",
        encoding="utf-8",
    )
    (backend / "backend-shard-files.txt").write_text("test_example.py\n", encoding="utf-8")
    (backend / "backend-shard-1-collected.txt").write_text(f"{node_id}\n", encoding="utf-8")
    full = tmp_path / "candidate/backend/backend-full-collected.txt"
    full.parent.mkdir(parents=True)
    full.write_text(f"{node_id}\n", encoding="utf-8")
    env = {
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": str(ROOT / "backend"),
    }
    return backend, env


@pytest.fixture
def local_shard_workflow(tmp_path):
    return _prepare_local_shard_workflow(tmp_path)


def _run_local_shard(root, fixture, case, attempt):
    backend, env = fixture
    run = _shard_run()["run"].replace("${{ matrix.shard }}", "1")
    if "one process" in case:   # as for a head without pytest-xdist
        run = 'python() { if [ "$1" = "-c" ]; then return 1; fi; command python "$@"; }\n' + run
    result = subprocess.run(
        ["bash", "-e", "-c", run], cwd=backend, env=env | {"SHARD_TEST_CASE": case},
        capture_output=True, text=True, timeout=60,
    )
    upload = next(step for step in _jobs()["backend"]["steps"] if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert "always()" in upload["if"]
    artifact = root / "shard-artifacts" / f"backend-test-timings-1-attempt-{attempt}"
    artifact.mkdir(parents=True)
    for entry in upload["with"]["path"].splitlines():
        file = root / entry.replace("${{ matrix.shard }}", "1")
        shutil.copyfile(file, artifact / file.name)
    return result


def _run_local_gate(root, fixture):
    _, env = fixture
    step = next(step for step in _gate()["steps"] if step.get("name") == "Prove that the shards ran every test exactly once")
    run = step["run"].replace("${{ env.BACKEND_SHARDS }}", "1")
    return subprocess.run(["bash", "-e", "-c", run], cwd=root, env=env, capture_output=True, text=True, timeout=60)


@pytest.mark.invariant
def test_producer_and_aggregate_agree_on_pytest_failures(tmp_path_factory):
    # A dead worker in the one registered test: the known-flake entry must not hide it (#2781).
    cases = [("registered", 0, 0), ("unmatched", 1, 1), ("fixture", 1, 1), ("crash", 3, 1)]
    # A failed run guard fails the shard and the gate, also when the only failed test is registered.
    cases += [(f"registered, guard in {place}", 3, 1) for place in ("the failed worker", "another worker", "one process")]
    for case, expected, gated in cases:
        tmp_path = tmp_path_factory.mktemp("shard-workflow")
        workflow = _prepare_local_shard_workflow(tmp_path)
        producer = _run_local_shard(tmp_path, workflow, case, attempt=1)
        assert producer.returncode == expected, producer.stdout + producer.stderr
        gate = _run_local_gate(tmp_path, workflow)
        assert gate.returncode == gated, gate.stdout + gate.stderr


@pytest.mark.invariant
def test_a_failed_job_rerun_uses_the_newest_producer_result(tmp_path, local_shard_workflow):
    for attempt, (case, expected) in enumerate([("unmatched", 1), ("unmatched", 1), ("passing", 0)], start=1):
        producer = _run_local_shard(tmp_path, local_shard_workflow, case, attempt)
        assert producer.returncode == expected, producer.stdout + producer.stderr
        gate = _run_local_gate(tmp_path, local_shard_workflow)
        assert gate.returncode == expected, gate.stdout + gate.stderr
        assert f"shard 1: backend-test-timings-1-attempt-{attempt}" in gate.stdout


def _step(job: str, name: str) -> dict:
    return next(step for step in _jobs()[job]["steps"] if step.get("name") == name)


def _copy_tool(folder: Path, *names: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        shutil.copyfile(ROOT / "scripts/ci" / name, folder / name)


REDUCED = 'selection={"mode":"project"}\n'
WRITES = f"import os\nopen(os.environ['GITHUB_OUTPUT'], 'a').write({REDUCED!r})\n"


@pytest.mark.invariant
@pytest.mark.parametrize("event, selector, reported", [
    ("pull_request", None, ""), ("pull_request", "raise SystemExit(1)\n", ""),
    ("pull_request", WRITES + "raise SystemExit(120)\n", ""), ("pull_request", "", ""), ("push", "real", ""),
    ("pull_request", WRITES, REDUCED),
], ids=["base without a selector", "selector fails", "selector writes and then fails", "selector says nothing", "push",
        "selector succeeds"])
def test_the_scope_job_reports_a_selection_only_from_a_successful_selector(tmp_path, event, selector, reported):
    """#2797: any doubt reports no selection, which means the full suite. The selector comes from the base commit."""
    job = _jobs()["backend-scope"]
    checkout, step = job["steps"]
    assert checkout["with"]["ref"] == "${{ github.event.pull_request.base.sha }}"
    assert checkout["if"] == "github.event_name == 'pull_request'"
    # A failed checkout fails this job and skips the selector: no selection, and the shards still run (below).
    assert "continue-on-error" not in checkout and "if" not in step
    assert job["outputs"] == {"selection": "${{ steps.select.outputs.selection }}"}
    assert _jobs()["backend"]["if"] == "${{ !cancelled() }}"   # a failed scope job does not skip the shards
    tools = tmp_path / ".base-ci/scripts/ci"
    if selector == "real":
        _copy_tool(tools, "backend_areas.py", "backend_areas.json", "docs_only.py")
    elif selector is not None:
        tools.mkdir(parents=True)
        (tools / "backend_areas.py").write_text(selector, encoding="utf-8")
    out = tmp_path / "out"
    out.touch()
    done = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, capture_output=True, text=True, timeout=60,
                          env={**os.environ, "GITHUB_OUTPUT": str(out), "GITHUB_EVENT_NAME": event})
    assert done.returncode == 0, done.stdout + done.stderr
    assert out.read_text(encoding="utf-8") == reported


TESTS = [f"tests/test_{name}.py" for name in "abcde"] + ["tests/upgrade/test_u.py"]


def _selection(mode: str) -> str:
    wide = TESTS[:4] if mode == "project" else []
    return json.dumps({"mode": mode, "reasons": ["why"], "project_wide": wide}, separators=(",", ":"))


@pytest.mark.invariant
@pytest.mark.parametrize("selection, expected", [
    ("", TESTS), (_selection("all"), TESTS), ("not json", TESTS), (_selection("project"), TESTS[:4]),
], ids=["no selection", "mode all", "unreadable", "reduced"])
def test_shards_and_gate_run_the_same_files_and_reduce_only_on_the_base_planner(tmp_path, selection, expected):
    """#2797: a full run uses the planner of the tested tree, as before; a reduced run uses only the base planner."""
    reduced = expected != TESTS
    for job in ("backend", "backend-gate"):
        planner = _step(job, "Check out the shard planner of the pull request base")
        assert planner["with"]["ref"] == "${{ github.event.pull_request.base.sha }}"
    for root in (tmp_path, tmp_path / "candidate"):
        for name in TESTS:
            path = root / "backend" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"def test_{Path(name).stem}():\n    pass\n", encoding="utf-8")
    # The planner that must not be used fails the step.
    used, unused = (".base-ci", ".") if reduced else (".", ".base-ci")
    _copy_tool(tmp_path / used / "scripts/ci", "backend_shards.py", "backend_shard_weights.json")
    (tmp_path / unused / "scripts/ci").mkdir(parents=True, exist_ok=True)
    (tmp_path / unused / "scripts/ci/backend_shards.py").write_text("raise SystemExit(3)\n", encoding="utf-8")
    summary = tmp_path / "summary"
    env = {**os.environ, "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
           "PYTHONPATH": "", "SELECTION": selection, "GITHUB_STEP_SUMMARY": str(summary)}

    def run(step, cwd):
        script = step["run"].replace("${{ env.BACKEND_SHARDS }}", "4")
        assert step["env"]["SELECTION"] == "${{ needs.backend-scope.outputs.selection }}"
        return script, subprocess.run(["bash", "-e", "-c", script], cwd=cwd, env=env, capture_output=True, text=True,
                                      timeout=120)

    collected = []
    for shard in "1234":
        step = dict(_step("backend", "Collect the test identities of this shard"))
        step["run"] = step["run"].replace("${{ matrix.shard }}", shard)
        _, done = run(step, tmp_path / "backend")
        assert done.returncode == 0, done.stdout + done.stderr
        collected += (tmp_path / f"backend/backend-shard-{shard}-collected.txt").read_text().splitlines()
    _, done = run(_step("backend-gate", "Collect the full backend suite"), tmp_path / "candidate/backend")
    assert done.returncode == 0, done.stdout + done.stderr
    full = (tmp_path / "candidate/backend/backend-full-collected.txt").read_text().splitlines()

    assert sorted(line.split("::")[0] for line in collected) == sorted(line.split("::")[0] for line in full) == expected
    # A reduced run says what it left out and why.
    assert ("tests/upgrade/test_u.py" in done.stdout and "why" in done.stdout) is reduced


@pytest.mark.invariant
def test_only_successive_runs_of_one_pull_request_cancel_each_other():
    """#2780: every push keeps its own full run, so a later push to master or a release branch cancels nothing."""
    concurrency = _workflow()["concurrency"]
    assert concurrency["cancel-in-progress"] is True

    def group(run_id, ref, number=None):
        context = {"github.event.pull_request.number": number, "github.run_id": run_id, "github.ref": ref}
        return re.sub(r"\$\{\{(.*?)\}\}",
                      lambda found: str(next(filter(None, (context[term.strip()] for term in found[1].split("||"))))),
                      concurrency["group"])

    master, release = "refs/heads/master", "refs/heads/release/v4.7"
    pushes = [group(101, master), group(102, master), group(201, release), group(202, release)]   # a run ID is unique
    assert len(set(pushes)) == 4
    assert group(103, "refs/pull/7/merge", 7) == group(104, "refs/pull/7/merge", 7) != group(105, "refs/pull/8/merge", 8)


@pytest.mark.invariant
def test_no_job_adds_a_permission_and_the_real_sudo_job_is_unchanged():
    workflow = _workflow()
    assert workflow["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert all("permissions" not in job for job in workflow["jobs"].values())
    sudo = workflow["jobs"]["real-sudo"]
    assert sudo["name"] == "Hosted real-sudo attach" and sudo["timeout-minutes"] == 20
