"""The registry is validated by both required gates, including docs-only runs."""

import json
import runpy
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci/known_flakes.py"
REGISTRY = ROOT / ".github/known-flakes.json"
TODAY = date(2026, 11, 26)
RECORD = {
    "test_id": "tests/test_example.py::test_operation",
    "failure_signature": "TimeoutError: operation did not respond",
    "issue": 123,
    "expires_on": "2026-11-26",
}
validate = runpy.run_path(str(SCRIPT))["validate"]


@pytest.mark.invariant
def test_registry_has_unique_test_ids():
    errors = validate([RECORD, RECORD | {"issue": 456}], TODAY)
    assert len(errors) == 1
    assert "Duplicate test ID" in errors[0] and RECORD["test_id"] in errors[0]


@pytest.mark.invariant
def test_rejects_malformed_records():
    cases = [
        ({}, "expected exactly"),
        (RECORD | {"unknown": True}, "expected exactly"),
        (RECORD | {"test_id": " "}, "test_id"),
        (RECORD | {"failure_signature": "["}, "not a valid regex"),
        (RECORD | {"failure_signature": ""}, "nonempty regex"),
        (RECORD | {"issue": True}, "positive integer"),
        (RECORD | {"issue": 0}, "positive integer"),
        (RECORD | {"expires_on": "2026-02-29"}, "YYYY-MM-DD"),
        (RECORD | {"expires_on": "20261126"}, "YYYY-MM-DD"),
    ]
    for entry, expected in cases:
        assert expected in validate([entry], TODAY)[0]


@pytest.mark.invariant
def test_registry_must_be_an_array():
    assert "expected an array" in validate({"records": [RECORD]}, TODAY)[0]


@pytest.mark.invariant
def test_expiry_uses_the_calendar_day():
    assert validate([], TODAY) == []
    assert validate([RECORD | {"expires_on": None}], TODAY) == []
    assert validate([RECORD], TODAY) == []
    assert validate([RECORD | {"expires_on": "2026-11-27"}], TODAY) == []
    errors = validate([RECORD | {"expires_on": "2026-11-25"}], TODAY)
    assert len(errors) == 1
    assert "expired" in errors[0] and RECORD["test_id"] in errors[0] and "issue #123" in errors[0]


@pytest.mark.invariant
def test_cli_rejects_duplicate_json_fields_and_missing_registry(tmp_path):
    registry = tmp_path / "known-flakes.json"

    def run():
        return subprocess.run(
            [sys.executable, str(SCRIPT), str(registry)], text=True, capture_output=True, check=False,
        )

    missing = run()
    assert missing.returncode == 1 and "Could not read" in missing.stderr
    registry.write_text('[{"test_id":"first","test_id":"second"}]', encoding="utf-8")
    duplicate = run()
    assert duplicate.returncode == 1 and "duplicate field" in duplicate.stderr
    registry.write_text(REGISTRY.read_text(encoding="utf-8"), encoding="utf-8")
    assert run().returncode == 0


@pytest.mark.invariant
def test_required_gate_enforces_expiry_using_the_effective_registry(tmp_path_factory):
    cases = [
        ("backend-tests.yml", "backend-gate"),
        ("e2e.yml", "e2e"),
    ]
    for workflow, gate_id in cases:
        tmp_path = tmp_path_factory.mktemp("case")
        jobs = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8"))["jobs"]
        steps = jobs[gate_id]["steps"]
        step_index, validation = next(
            (index, step) for index, step in enumerate(steps)
            if step.get("name") == "Validate the known-flakes registry"
        )
        assert "if" not in validation and not validation.get("continue-on-error", False)
        candidate, tooling = [step for step in steps[:step_index] if step.get("uses", "").startswith("actions/checkout@")]
        assert [step["with"]["ref"] for step in (candidate, tooling)] == [
            "${{ github.event.pull_request.head.sha || github.sha }}", "${{ github.workflow_sha }}",
        ]
        assert "if" not in tooling
        assert set(tooling["with"]["sparse-checkout"].split()) == {"scripts/ci", ".github"}
        if gate_id == "e2e":
            assert candidate["if"] == "needs.e2e-scope.outputs.run_suites == 'true'"

        validator = tmp_path / ".workflow-ci/scripts/ci/known_flakes.py"
        validator.parent.mkdir(parents=True)
        shutil.copyfile(SCRIPT, validator)
        registry = tmp_path / ".workflow-ci/.github/known-flakes.json"
        registry.parent.mkdir(parents=True)

        def run():
            return subprocess.run(
                ["bash", "-e", "-c", validation["run"]], cwd=tmp_path, text=True, capture_output=True, check=False,
            )

        # An older head or a docs-only E2E run may have no candidate registry at all.
        registry.write_text("[]", encoding="utf-8")
        assert run().returncode == 0

        candidate_registry = tmp_path / "candidate/.github/known-flakes.json"
        candidate_registry.parent.mkdir(parents=True)
        candidate_registry.write_text("[]", encoding="utf-8")
        registry.write_text(json.dumps([RECORD | {"expires_on": "2000-01-01"}]), encoding="utf-8")
        expired = run()
        assert expired.returncode == 1
        assert RECORD["test_id"] in expired.stderr and "issue #123" in expired.stderr

        # The effective tree also contains a pull request's edits, such as renewing an entry.
        registry.write_text(json.dumps([RECORD | {"expires_on": "9999-12-31"}]), encoding="utf-8")
        assert run().returncode == 0
        registry.unlink()
        missing = run()
        assert missing.returncode == 1 and "Could not read" in missing.stderr
