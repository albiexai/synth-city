"""When CI can skip product suites for documentation and standalone client changes."""
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "docs_only.py"
spec = importlib.util.spec_from_file_location("docs_only", SCRIPT)
docs_only = importlib.util.module_from_spec(spec)
spec.loader.exec_module(docs_only)


def change(filename, status="modified", previous=None):
    row = {"filename": filename, "status": status}
    if previous:
        row["previous_filename"] = previous
    return row


@pytest.mark.invariant
def test_non_product_only_classification():
    cases = [
        ([change("docs/plans/x/01-audit.md"), change("docs/guide/index.md")], True),
        ([change("README.md"), change("CHANGELOG.md")], True),
        ([change("docs/.vitepress/config.ts")], True),
        ([change("docs/guide/index.md"), change("backend/app/main.py")], False),
        ([change("frontend/e2e/README.md")], False),  # Markdown outside docs/ and the root can be app content
        ([change("backend/app/old.py", status="removed")], False),
        ([change("docs/moved.md", status="renamed", previous="backend/app/moved.md")], False),
        ([change("docs/new.md", status="renamed", previous="docs/old.md")], True),
        ([change("clients/mobile/lib/main.dart")], True),
        ([change("clients/mobile/lib/main.dart"), change("docs/guide/index.md")], True),
        ([change("clients/mobile/lib/main.dart"), change("backend/app/main.py")], False),
        ([change("backend/moved.py", status="renamed", previous="clients/mobile/moved.py")], False),
        ([change("clients/mobile/moved.py", status="renamed", previous="backend/moved.py")], False),
        ([change("clients/mobile/moved.py", status="renamed")], False),
        ([change("clients/synth/cmd/synth/main.go")], True),
        ([change("clients/synth/cmd/synth/main.go"), change("README.md"), change("clients/mobile/pubspec.yaml")], True),
        ([change("clients/synth/cmd/synth/main.go"), change("backend/app/main.py")], False),
        ([change("clients/synth/new.go", status="renamed", previous="clients/synth/old.go")], True),
        ([change("clients/synth-scripts/run.sh")], False),
        ([change(".github/workflows/e2e.yml")], False),
        ([change(".github/workflows/mobile.yml")], False),
        ([change(".github/workflows/tui.yml")], False),
        ([change("README.txt")], False),
        ([], False),
    ]
    for files, expected in cases:
        assert docs_only.is_non_product_only(files) is expected, files


@pytest.mark.invariant
def test_any_failure_runs_the_suites(tmp_path, monkeypatch):
    output = tmp_path / "out"
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 7, "changed_files": 1}}))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    def broken(*_args):
        raise OSError("network down")

    monkeypatch.setattr(docs_only, "pull_request_files", broken)
    docs_only.main()
    assert output.read_text() == "run_suites=true\n"


@pytest.mark.invariant
def test_a_push_always_runs_the_suites(tmp_path, monkeypatch):
    output = tmp_path / "out"
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 7, "changed_files": 1}}))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(docs_only, "pull_request_files", lambda *_args: [change("clients/mobile/pubspec.yaml")])
    docs_only.main()
    assert output.read_text() == "run_suites=true\n"


@pytest.mark.invariant
def test_a_non_product_only_pull_request_skips_the_suites(tmp_path, monkeypatch):
    output = tmp_path / "out"
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 7, "changed_files": 3}}))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(
        docs_only, "pull_request_files",
        lambda *_args: [change("README.md"), change("clients/mobile/pubspec.yaml"), change("clients/synth/go.mod")],
    )
    docs_only.main()
    assert output.read_text() == "run_suites=false\n"


@pytest.mark.invariant
def test_an_incomplete_file_list_runs_the_suites(tmp_path, monkeypatch):
    output = tmp_path / "out"
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 7, "changed_files": 3}}))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(docs_only, "pull_request_files", lambda *_args: [change("docs/a.md")])
    docs_only.main()
    assert output.read_text() == "run_suites=true\n"


@pytest.mark.invariant
def test_whatsapp_only_pull_request_skips_suites(tmp_path, monkeypatch):
    output = tmp_path / "out"
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 7, "changed_files": 2}}))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(
        docs_only, "pull_request_files",
        lambda *_args: [change("clients/whatsapp/go.mod"), change("clients/whatsapp/internal/store/store.go")],
    )
    docs_only.main()
    assert output.read_text() == "run_suites=false\n"
    for name in ("clients/whatsapp-tools/run.sh", ".github/workflows/whatsapp.yml"):
        assert docs_only.is_non_product_only([change(name)]) is False, name
