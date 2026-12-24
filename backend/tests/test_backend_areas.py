"""Which backend tests CI runs for a pull request, and the two lists that decide it (#2780)."""
import ast
import importlib.util
import json
import posixpath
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
    ([change("docs/guide/remote-access.md")], "project"),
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
        "new-top-level/thing.py")),                       # the last one: a path the map does not know
    [], [{"status": "modified"}], [change("docs/a.md", "renamed")],   # the last one: no old path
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
    {"changed": 2}, {"event_text": "not json"},
])
def test_a_push_or_a_failed_selection_runs_everything(tmp_path, monkeypatch, doubt):
    assert _run_selector(tmp_path, monkeypatch, **doubt)["mode"] == "all"


@pytest.mark.invariant
@pytest.mark.parametrize("text", [None, "not json", "{}"])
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
])
def test_no_usable_selection_runs_everything(raw):
    assert shards.apply(FILES, raw) == FILES


@pytest.mark.invariant
def test_merged_pull_requests_select_the_expected_tests():
    replay = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert len(replay) == 10
    got = {row["number"]: areas.select([change(name, status) for status, name in row["files"]], MAP)["mode"]
           for row in replay}
    assert got == {row["number"]: row["mode"] for row in replay}


# The two list checks. They read the test sources, so that a new read cannot stay off the lists.

def _up(path, steps):
    for _ in range(steps):
        path = posixpath.normpath(posixpath.join(path, ".."))
    return path


def _resolve(node, names, file):
    """The repository path of an expression built from __file__, or None."""
    if isinstance(node, ast.Name):
        return file if node.id == "__file__" else names.get(node.id)
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        base = _resolve(node.value, names, file)
        return None if base is None else _up(base, 1)
    if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents"
            and isinstance(node.slice, ast.Constant)):
        base = _resolve(node.value.value, names, file)
        return None if base is None else _up(base, node.slice.value + 1)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        base = _resolve(node.left, names, file)
        if base is None or not isinstance(node.right, ast.Constant):
            return None
        return posixpath.normpath(posixpath.join(base, str(node.right.value)))
    if isinstance(node, ast.Call):
        name = ast.unparse(node.func)
        if isinstance(node.func, ast.Attribute) and node.func.attr in ("resolve", "absolute"):
            return _resolve(node.func.value, names, file)
        if name in ("Path", "pathlib.Path", "str", "os.path.abspath", "os.path.realpath") and node.args:
            return _resolve(node.args[0], names, file)
        if name == "os.path.dirname" and node.args:
            base = _resolve(node.args[0], names, file)
            return None if base is None else _up(base, 1)
    return None


def _leaves_backend(source, file):
    """True when the file reaches outside backend/, or uses __file__ in a way that cannot be resolved."""
    tree = ast.parse(source)
    names = {}
    for _ in range(2):
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                value = _resolve(node.value, names, file)
                if value is not None:
                    names[node.targets[0].id] = value
    for node in ast.walk(tree):
        if isinstance(node, ast.expr):
            path = _resolve(node, names, file)
            if path is not None and path != "backend" and not path.startswith("backend/"):
                return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("../../"):
            return True
        for child in ast.iter_child_nodes(node):   # __file__ handed to something that is not understood
            if isinstance(child, ast.Name) and child.id == "__file__" and _resolve(node, names, file) is None:
                return True
    return False


def _imported(source, module):
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                base = ".".join(module.split(".")[:-node.level] + ([base] if base else []))
            found |= {base, *(f"{base}.{alias.name}" for alias in node.names)}
    return found


def _modules(folder):
    return {".".join(p.relative_to(ROOT / "backend").with_suffix("").parts).removesuffix(".__init__"): p
            for p in (ROOT / "backend" / folder).rglob("*.py")}


@pytest.mark.invariant
def test_a_test_that_leaves_backend_is_on_a_list():
    assert _leaves_backend("from pathlib import Path\nR = Path(__file__).resolve().parents[3]\n", "backend/tests/a/t.py")
    assert _leaves_backend("import x\nR = x.anything(__file__)\n", "backend/tests/t.py")   # unresolved counts
    assert not _leaves_backend("from pathlib import Path\nB = Path(__file__).parents[1]\n", "backend/tests/t.py")

    modules = _modules("tests")
    sources = {name: path.read_text(encoding="utf-8") for name, path in modules.items()}
    leaving = {name for name, path in modules.items()
               if _leaves_backend(sources[name], path.relative_to(ROOT).as_posix())}
    imports = {name: {d for d in _imported(sources[name], name) if d in modules and not d.endswith("conftest")}
               for name in modules}
    while True:
        more = {name for name in modules if name not in leaving and imports[name] & leaving}
        if not more:
            break
        leaving |= more
    missing = sorted(
        relative for name in leaving
        if (relative := modules[name].relative_to(ROOT / "backend").as_posix()) in shards.test_files()
        and not relative.startswith("tests/upgrade/")   # these follow the upgrade list
        and not any(areas.matches(relative, entry) for entry in MAP["project_wide"]))
    assert missing == [], "add these to project_wide in scripts/ci/backend_areas.json"


@pytest.mark.invariant
def test_the_upgrade_list_covers_the_upgrade_imports():
    app, tests = _modules("app"), _modules("tests")
    known = {**app, **tests}

    def imports(name, everywhere=False):
        source = known[name].read_text(encoding="utf-8")
        if not everywhere:
            tree = ast.parse(source)
            tree.body = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
            source = ast.unparse(tree)
        return {d for d in _imported(source, name) if d in known}

    entry = [m for m in app if m == "app.database" or "upgrade" in m]
    needed, todo = set(entry), [d for m in entry for d in imports(m)]
    while todo:
        name = todo.pop()
        if name not in needed and name in app:
            needed.add(name)
            todo += imports(name)
    needed |= {d for name in tests if name.startswith("tests.upgrade") for d in imports(name, True)}
    uncovered = sorted(
        path for name in needed
        if (path := known[name].relative_to(ROOT).as_posix()) != "backend/app/__init__.py"
        and areas.select([change(path)], MAP)["mode"] != "all")
    assert uncovered == [], "add these to upgrade in scripts/ci/backend_areas.json"
