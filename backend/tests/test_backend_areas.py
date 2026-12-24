"""Which backend tests CI runs for a pull request, and the two lists that decide it (#2780)."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / "scripts" / "ci"
FIXTURE = Path(__file__).with_name("fixtures") / "ci" / "backend_area_replay.json"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, CI / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


areas = _load("backend_areas")
shards = _load("backend_shards")
MAP = areas.load_map()


def change(filename, status="modified", previous=None):
    row = {"filename": filename, "status": status}
    if previous:
        row["previous_filename"] = previous
    return row


@pytest.mark.invariant
@pytest.mark.parametrize("rows, mode", [
    ([change("docs/features/hooks.md")], "project"),
    ([change("frontend/src/features/x/Page.tsx"), change("clients/mobile/lib/a.dart"), change("ROADMAP.md")], "project"),
    ([change("backend/app/services/plugin_service.py")], "backend"),
    ([change("docs/changelog.md")], "backend"),            # a backend test reads it
    ([change("scripts/factory-fixtures.py")], "backend"),
    ([change("backend/app/database.py")], "all"),          # upgrade-relevant
    ([change("scripts/install.sh")], "all"),
    ([change("frontend/src/contexts/ProviderContext.tsx")], "all"),
    ([change("docs/a.md", "renamed", "backend/app/services/a.py")], "backend"),   # the old path counts
    ([change("backend/app/services/a.py", "renamed", "docs/a.md")], "backend"),   # the new path counts
    ([change("docs/b.md", "renamed", "docs/a.md")], "project"),
    *(([change(path)], "backend") for path in (
        "clients/mobile/pubspec.yaml", "clients/mobile/lib/app_version.g.dart", "clients/mobile/tool/release_apk.py",
        "clients/synth/Makefile", "docs/.vitepress/config.ts", "docs/public/favicon.svg", "docs/guide/index.md",
        "docs/index.md", "docs/features/agent-bridge.md", "docs/api/agent-mail.md")),
])
def test_each_area_selects_its_tests(rows, mode):
    assert areas.select(rows, MAP)["mode"] == mode


@pytest.mark.invariant
@pytest.mark.parametrize("rows", [
    *([change("docs/x.md"), change(path)] for path in (
        "scripts/ci/backend_areas.py", "scripts/ci/backend_areas.json", ".github/workflows/e2e.yml",
        "backend/pyproject.toml", "backend/tests/conftest.py", "backend/tests/agent_mail/conftest.py",
        "backend/tests/ci_shard_identity.py", "backend/tests/fixtures/ci/backend_area_replay.json",
        "backend/requirements.txt", "backend/uv.lock", "frontend/package-lock.json", "clients/mobile/pubspec.lock",
        "scripts/factory-check-requirements.txt", "docs/requirements.txt", "docs/requirements/base.in",
        "backend/requirements.in", "backend/requirements-dev.in", "backend/requirements-dev.yml",
        "docs/dev-requirements.in", "requirements.in",
        "frontend/conftest.py", "frontend/pnpm-lock.yaml", "clients/synth/go.sum", "docs/pytest.ini",
        "clients/tool/pyproject.toml",
        "new-top-level/thing.py")),                       # the last one: a path the map does not know
    [], [{"status": "modified"}], [change("docs/a.md", "renamed")],   # the last one: no old path
    [change("docs/a.md", "renamed", "docs/requirements.txt")],
    [change("backend/app/a.py", "renamed", "backend/requirements.in")],
    [change("backend/requirements-dev.in", "renamed", "backend/app/a.py")],
])
def test_a_change_that_cannot_be_narrowed_runs_everything(rows):
    assert areas.select(rows, MAP)["mode"] == "all"


def _run_selector(tmp_path, monkeypatch, *, event="pull_request", changed=1, files=None, event_text=None):
    out = tmp_path / "out"
    payload = tmp_path / "event.json"
    payload.write_text(event_text or json.dumps({"pull_request": {"number": 7, "changed_files": changed}}))
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(payload))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    def listed(*_args):
        if isinstance(files, Exception):
            raise files
        return files if files is not None else [change("docs/x.md")]

    monkeypatch.setattr(areas.docs_only, "pull_request_files", listed)
    areas.main()
    return json.loads(out.read_text().removeprefix("selection="))


@pytest.mark.invariant
@pytest.mark.parametrize("doubt", [
    {"event": "push"}, {"event": "workflow_dispatch"}, {"files": OSError("api down")},
    {"changed": 2}, {"changed": 2, "files": [change("docs/x.md")] * 2}, {"event_text": "not json"},
])
def test_a_push_or_a_failed_selection_runs_everything(tmp_path, monkeypatch, doubt):
    assert _run_selector(tmp_path, monkeypatch, **doubt)["mode"] == "all"


@pytest.mark.invariant
@pytest.mark.parametrize("text", [
    None, "not json", "{}", "[]", json.dumps(MAP | {"upgrade": {}}), json.dumps(MAP | {"project_wide": []}),
    json.dumps({name: entries for name, entries in MAP.items() if name != "light"}),
])
def test_an_absent_or_unreadable_map_runs_everything(tmp_path, monkeypatch, text):
    path = tmp_path / "map.json"
    if text is not None:
        path.write_text(text)
    monkeypatch.setattr(areas, "MAP_PATH", path)
    assert _run_selector(tmp_path, monkeypatch)["mode"] == "all"


FILES = [f"tests/test_{n}.py" for n in range(5)] + [f"tests/upgrade/test_{n}.py" for n in range(2)]


def _selection(mode, *wide):
    return json.dumps({"mode": mode, "project_wide": list(wide), "reasons": []})


@pytest.mark.invariant
def test_the_planner_applies_a_selection():
    wide = (*FILES[:4], "tests/upgrade/test_1.py")
    assert shards.apply(FILES, _selection("project", *wide)) == list(wide)
    assert shards.apply(FILES, _selection("backend", "tests/upgrade/test_1.py")) == [*FILES[:5], FILES[6]]
    assert shards.apply(FILES, _selection("all")) == FILES


@pytest.mark.invariant
@pytest.mark.parametrize("raw", [
    "", "not json", "[]", _selection("project"), _selection("project", *FILES[:3]),   # fewer than one per shard
    _selection("nothing", *FILES[:5]), json.dumps({"mode": "project"}),
    json.dumps({"mode": "project", "project_wide": "tests/"}),
    _selection("backend"), _selection("backend", "tests/test_gone.py"), _selection("backend", 7),
])
def test_no_usable_selection_runs_everything(raw):
    assert shards.apply(FILES, raw) == FILES


@pytest.mark.invariant
@pytest.mark.parametrize("path", ["docs/x.md", "backend/app/services/plugin_service.py"])
def test_reduced_modes_keep_the_upgrade_tests_that_read_current_files(path):
    selection = areas.select([change(path)], MAP)
    kept = shards.apply(shards.test_files(), json.dumps(selection))
    assert selection["mode"] != "all"
    assert {f"tests/upgrade/test_{name}.py" for name in (
        "database_startup", "home_startup", "reference_startup", "recovery_contract", "opaque_constants")} <= set(kept)
    assert "tests/upgrade/test_home_move.py" not in kept


@pytest.mark.invariant
def test_merged_pull_requests_select_the_expected_tests():
    replay = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert len(replay) == 10
    got = {row["number"]: areas.select([change(name, status) for status, name in row["files"]], MAP)["mode"]
           for row in replay}
    assert got == {row["number"]: row["mode"] for row in replay}


# The two list checks. They read the test sources, so that a new read cannot stay off the lists.
