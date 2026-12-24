"""The two inventories in scripts/ci/backend_areas.json, checked against the test sources (#2804).

A test that reads a current file outside backend/ must be in ``project_wide``. A file that the upgrade
code or an upgrade test imports must select every test. The checks parse source text and run none of it.
Paths are relative to the repository root ("."); tests run with backend/ as the working directory.
"""
import ast
import fnmatch
import posixpath
import re
from pathlib import Path

import pytest

from tests.test_backend_areas import MAP, areas, change, shards

ROOT = Path(__file__).resolve().parents[2]
PINNED = re.compile(r"[0-9a-f]{40}|v\d+\.\d+\.\d+")   # a commit, or a release tag


def _join(base, *parts):
    return posixpath.normpath(posixpath.join(base, *parts))


def _inside(path):
    return path == "backend" or path.startswith("backend/")


def _text(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _child(base, parts):
    words = [_text(part) for part in parts]
    return None if base is None or None in words else _join(base, *words)


def _dotted(node):
    """"a.b.c" for a chain of names, else None."""
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return None if base is None else f"{base}.{node.attr}"
    return node.id if isinstance(node, ast.Name) else None


def _resolve(node, names, file):
    """The repository path of a path expression, or None when it is not known."""
    if isinstance(node, ast.Name):
        return file if node.id == "__file__" else names.get(node.id)
    if isinstance(node, ast.Attribute):
        if node.attr != "parent":
            return names.get(_dotted(node))   # helper.ROOT
        base = _resolve(node.value, names, file)
        return None if base is None else _join(base, "..")
    if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents"
            and isinstance(node.slice, ast.Constant)):
        base = _resolve(node.value.value, names, file)
        return None if base is None else _join(base, *[".."] * (node.slice.value + 1))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _child(_resolve(node.left, names, file), [node.right])
    if not isinstance(node, ast.Call):
        return None
    function = _dotted(node.func)
    method = node.func.attr if isinstance(node.func, ast.Attribute) else None
    if function in ("Path.cwd", "pathlib.Path.cwd", "os.getcwd"):
        return "backend"
    if method in ("resolve", "absolute"):
        return _resolve(node.func.value, names, file)
    if method == "joinpath":
        return _child(_resolve(node.func.value, names, file), node.args)
    if not node.args:
        return "backend" if function in ("Path", "pathlib.Path") else None
    first, rest = node.args[0], node.args[1:]
    if function == "os.path.dirname":
        base = _resolve(first, names, file)
        return None if base is None else _join(base, "..")
    if function in ("Path", "pathlib.Path") and _text(first) is not None:   # relative to the working directory
        return None if _text(first).startswith("/") else _child(_join("backend", _text(first)), rest)
    if function in ("Path", "pathlib.Path", "str", "os.fspath", "os.path.abspath", "os.path.realpath", "os.path.join"):
        return _child(_resolve(first, names, file), rest)
    return None


def _history_only(call, constants):
    """`git rev-parse|archive` of a pinned commit reads Git objects, not current files."""
    if not (isinstance(call, ast.Call) and call.args and isinstance(call.args[0], ast.List)):
        return False
    words = [constants.get(item.id) if isinstance(item, ast.Name) else _text(item) for item in call.args[0].elts]
    return (len(words) > 2 and words[0] == "git" and words[1] in ("rev-parse", "archive")
            and words[2] is not None and PINNED.fullmatch(re.split(r"[:^]", words[2])[0]) is not None)


def _is_child(node, use):
    """True when the text is joined onto another path, so its base gives it its meaning."""
    if isinstance(use, ast.BinOp) and isinstance(use.op, ast.Div):
        return use.right is node
    if not isinstance(use, ast.Call):
        return False
    if isinstance(use.func, ast.Attribute) and use.func.attr == "joinpath":
        return True
    return _dotted(use.func) in ("os.path.join", "Path", "pathlib.Path") and use.args[0] is not node


def _is_path(use, parent):
    """True when a bare ".." is used as a path: a call argument, a command word or an assigned value."""
    if isinstance(use, ast.List):
        use = parent.get(use)
    if isinstance(use, ast.Call):
        return not (isinstance(use.func, ast.Attribute) and use.func.attr in ("split", "rsplit", "partition", "replace"))
    return isinstance(use, (ast.keyword, ast.Assign, ast.AnnAssign))


def _only_named(node, use, parent):
    """True when the value only gets a plain name outside a class body; the name's uses are then followed."""
    if not (isinstance(use, (ast.Assign, ast.AnnAssign)) and use.value is node):
        return False
    targets = use.targets if isinstance(use, ast.Assign) else [use.target]
    return len(targets) == 1 and isinstance(targets[0], ast.Name) and not isinstance(parent[use], ast.ClassDef)


def _fixed_index(node, use):
    """True for ``<path>.parents[<number>]``."""
    return isinstance(use, ast.Subscript) and use.value is node and isinstance(use.slice, ast.Constant)


def _reads(tree, file, names, constants):
    """What the source reaches outside backend/: each path, or "?" for an unclear use of __file__."""
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for node in ast.walk(tree):
        text = _text(node)
        use = parent.get(node)
        # A path relative to backend/, not one that is joined onto another path.
        if text and not _is_child(node, use) and (text.startswith("../") or text == ".." and _is_path(use, parent)):
            target = _join("backend", text)
            fixed = re.split(r"[*?\[]", target)[0]   # a glob is judged by the folder in front of it
            if text.startswith("../../") or (not _inside(target) and (ROOT / fixed).exists()):
                yield target
        if isinstance(node, ast.Name) and node.id == "__file__" and _resolve(parent[node], names, file) is None:
            yield "?"
        if isinstance(node, ast.Attribute) and node.attr == "__file__" and _resolve(node, names, file) is None:
            yield "?"   # the file of a module that is not known
        if (isinstance(node, ast.Attribute) and node.attr == "parents" and not _fixed_index(node, use)
                and _resolve(node.value, names, file) is not None):
            yield "?"   # any parent of a known path, up to the repository root
        if not isinstance(node, ast.expr) or isinstance(getattr(node, "ctx", None), ast.Store):
            continue
        path = _resolve(node, names, file)
        if path is None or _inside(path) or (isinstance(use, ast.expr) and _resolve(use, names, file) is not None):
            continue
        if path == "." and (_only_named(node, use, parent)
                            or isinstance(use, ast.keyword) and use.arg == "cwd"
                            and _history_only(parent[use], constants)):
            continue   # the root is only named here, or only Git history is read from it
        yield path


def _modules(sources):
    """Dotted module name to (file, tree), for a map of repository file to source."""
    return {file.removeprefix("backend/").removesuffix(".py").removesuffix("/__init__").replace("/", "."):
            (file, ast.parse(source)) for file, source in sources.items()}


def _from(node, module):
    """The module that an ``from ... import`` names."""
    if not node.level:
        return node.module or ""
    return ".".join(module.split(".")[:-node.level] + ([node.module] if node.module else []))


def _imports(nodes, module):
    found = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = _from(node, module)
            found |= {base, *(f"{base}.{alias.name}" for alias in node.names)}
    return found


def _names(module, modules, memo):
    """The path names and text constants of a module, with those that it imports."""
    if module in memo:
        return memo[module]
    names, constants = memo[module] = {}, {}
    file, tree = modules[module]
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        for alias in node.names:
            base = _from(node, module) if isinstance(node, ast.ImportFrom) else None
            whole = alias.name if base is None else f"{base}.{alias.name}"
            source = f"backend/{whole.replace('.', '/')}"
            for path in (f"{source}.py", f"{source}/__init__.py"):   # a backend module: its __file__ is known
                if (ROOT / path).is_file():
                    names[f"{alias.asname or alias.name}.__file__"] = path
            if whole in modules:   # a module: helper.ROOT
                other = _names(whole, modules, memo)[0]
                names.update({f"{alias.asname or alias.name}.{name}": path for name, path in other.items()})
            elif base in modules:   # a name from a module
                for mine, theirs in zip((names, constants), _names(base, modules, memo)):
                    if alias.name in theirs:
                        mine[alias.asname or alias.name] = theirs[alias.name]
    for _ in range(2):
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                target = node.targets[0] if isinstance(node, ast.Assign) else node.target
                if not isinstance(target, ast.Name):
                    continue
                if _text(node.value) is not None:
                    constants[target.id] = _text(node.value)
                path = _resolve(node.value, names, file)
                if path is not None and _inside(names.get(target.id, "backend")):
                    names[target.id] = path   # of several values, one outside backend/ stays
    return names, constants


def scan(sources):
    """For each test source file: the paths that it reaches outside backend/, itself or through imports."""
    modules, memo = _modules(sources), {}
    found = {name: set(_reads(tree, file, *_names(name, modules, memo))) for name, (file, tree) in modules.items()}
    imports = {name: _imports(ast.walk(tree), name) & modules.keys() for name, (_, tree) in modules.items()}
    for name in modules:   # pytest gives a conftest's fixtures to its folder without an import
        if name.endswith(".conftest"):
            for other in modules:
                if other != name and other.startswith(name.removesuffix("conftest")):
                    imports[other].add(name)
    changed = True
    while changed:
        changed = False
        for name in modules:
            inherited = set().union(*(found[other] for other in imports[name])) - found[name]
            if inherited:
                found[name] |= inherited
                changed = True
    return {modules[name][0]: paths for name, paths in found.items()}


def unlisted(found, wide):
    """Test files that read outside backend/ and are not on the project-wide list."""
    readers = [file.removeprefix("backend/") for file, paths in found.items() if paths]
    return sorted(
        file for file in readers
        if any(fnmatch.fnmatch(file.rsplit("/", 1)[-1], pattern) for pattern in shards.PATTERNS)
        and not any(areas.matches(file, entry) for entry in wide))


def light_inputs(found, areas_map):
    """Repository files that a test reads by name, but whose change selects only the project-wide tests."""
    inputs = {path for paths in found.values() for path in paths if (ROOT / path).is_file()}
    return sorted(path for path in inputs if areas.select([change(path)], areas_map)["mode"] == "project")


def uncovered_upgrade_imports(app, tests, areas_map):
    """Files that upgrade code or upgrade tests import, but whose change does not select every test."""
    modules = _modules(app | tests)

    def imported(name, everywhere):
        tree = modules[name][1]
        return _imports(ast.walk(tree) if everywhere else tree.body, name) & modules.keys()

    # The upgrade code: what it and start-up import at module level, through application modules.
    needed = {name for name, (file, _) in modules.items()
              if file in app and (name == "app.database" or "upgrade" in name)}
    # An import inside a function of the upgrade code counts too, but it is not followed further.
    direct = {other for name in needed for other in imported(name, True) if modules[other][0] in app}
    todo = [other for name in needed for other in imported(name, False)]
    while todo:
        name = todo.pop()
        if name not in needed and modules[name][0] in app:
            needed.add(name)
            todo += imported(name, False)
    # The upgrade tests and each test helper that they reach: every import, a deferred one too.
    helpers, todo = set(), [name for name in modules if name.startswith("tests.upgrade")]
    while todo:
        name = todo.pop()
        if name in helpers:
            continue
        helpers.add(name)
        for other in imported(name, True):
            if modules[other][0] in app:
                needed.add(other)
            else:
                todo.append(other)
    needed |= helpers | direct
    return sorted(
        file for name in needed
        if (file := modules[name][0]) != "backend/app/__init__.py"
        and areas.select([change(file)], areas_map)["mode"] != "all")


def _sources(folder):
    return {path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
            for path in (ROOT / "backend" / folder).rglob("*.py")}


TESTS = _sources("tests")
HEAD = "import os\nimport subprocess\nfrom pathlib import Path\n"


# --- Negative cases: each source must be caught ------------------------------------------------------------------

@pytest.mark.invariant
@pytest.mark.parametrize("body", [
    "list(Path(__file__).resolve().parents[3].rglob('*.md'))",
    "(Path.cwd().parent / 'VERSION').read_text()",
    "os.path.join(os.getcwd(), '..', 'VERSION')",
    "Path('../VERSION').read_text()",
    "open('../VERSION')",
    "R = Path(__file__).parents[2]\nfor name in NAMES:\n    (R / name).read_text()",   # an unclear root scan
    "R = Path(__file__).parents[2]\nsubprocess.run(['git', 'ls-files'], cwd=R)",
    "R = Path(__file__).parents[2]\nsubprocess.run(['git', 'archive', 'HEAD'], cwd=R)",
    "R = Path(__file__).parents[2]\nsubprocess.run(['git', 'show', 'main:VERSION'], cwd=R)",
    "anything(__file__)",
    # A root that is kept somewhere other than a plain name, or under a name with two values.
    "class T:\n    def f(self):\n        self.root = Path(__file__).parents[2]\n        (self.root / 'LICENSE').read_text()",
    "class T:\n    root = Path(__file__).parents[2]\n\ndef f():\n    (T.root / 'LICENSE').read_text()",
    "d = {}\nd['r'] = Path(__file__).parents[2]\n(d['r'] / 'LICENSE').read_text()",
    "def f():\n    root = Path(__file__).parents[2]\n    (root / 'LICENSE').read_text()\n"
    "def g():\n    root = Path(__file__).parents[1]",
    # A parent that no constant index names.
    "next(p for p in Path(__file__).resolve().parents if (p / 'LICENSE').exists())",
    "Path(__file__).parents[N]",
    "Path(__file__).parents[-4]",
    "(pathlib.Path.cwd().parent / 'VERSION').read_text()",
    "from app import config\nPath(config.__file__).resolve().parents[2].rglob('*.md')",
    "import app.config\nPath(app.config.__file__).parents[2].rglob('*.md')",
    "Path(load().__file__).read_text()",                                   # an unknown module
    "import glob\nglob.glob('../**/*.md')",
    "subprocess.run(['ls'], cwd='..')",
    "os.listdir('..')",
    "Path().resolve().parent.rglob('*.md')",
    "subprocess.run(['ls', '..'])",
    "R = '..'\nos.listdir(R)",
])
def test_an_unlisted_read_outside_backend_is_reported(body):
    for folder in ("tests", "tests/upgrade"):
        file = f"backend/{folder}/test_new.py"
        source = HEAD + body.replace("parents[2]", f"parents[{file.count('/')}]")   # the root, from this folder
        assert unlisted(scan({file: source}), []) == [f"{folder}/test_new.py"]


@pytest.mark.invariant
@pytest.mark.parametrize("helper, body", [
    ("ROOT = Path(__file__).parents[2]", "from tests.helper import ROOT\n(ROOT / 'VERSION').read_text()"),
    ("ROOT = Path(__file__).parents[2]", "from tests import helper\n(helper.ROOT / 'VERSION').read_text()"),
    ("def read():\n    return (Path(__file__).parents[2] / 'VERSION').read_text()", "from tests.helper import read"),
    ("def read():\n    return Path('../VERSION').read_text()", "from .helper import read"),
])
def test_a_read_through_a_helper_is_reported(helper, body):
    sources = {"backend/tests/helper.py": HEAD + helper, "backend/tests/test_new.py": HEAD + body}
    assert unlisted(scan(sources), []) == ["tests/test_new.py"]


@pytest.mark.invariant
def test_a_read_in_a_conftest_counts_for_its_folder_only():
    sources = {"backend/tests/a/conftest.py": HEAD + "V = Path('../VERSION').read_text()",
               "backend/tests/a/test_new.py": "", "backend/tests/b/test_other.py": ""}
    assert unlisted(scan(sources), []) == ["tests/a/test_new.py"]


@pytest.mark.invariant
@pytest.mark.parametrize("body", [
    "B = Path(__file__).parents[1]\n(B / 'app').rglob('*.py')",
    "from app import config\nPath(config.__file__).with_name('main.py').read_text()",
    "def test_x(tmp_path):\n    assert Path('/x') not in tmp_path.parents",
    "Path('app/main.py').read_text()",
    "SHA = 'a68a02cb768eb8fa9afa90df81871dbccc464a09'\nR = Path(__file__).parents[2]\n"
    "subprocess.run(['git', 'archive', SHA, 'frontend'], cwd=R)",
    "R = Path(__file__).parents[2]\nsubprocess.run(['git', 'rev-parse', 'v3.1.0^{commit}'], cwd=R)",
    "def test_x(tmp_path):\n    (tmp_path / '..', tmp_path.joinpath('..'), os.path.join(tmp_path, '../docs'))",
    "a, b = 'x..y'.split('..')\nfor name in ('.', '..'):\n    print(f'{a}..{b}')",
])
def test_a_read_inside_backend_or_of_pinned_history_is_not_reported(body):
    assert unlisted(scan({"backend/tests/test_new.py": HEAD + body}), []) == []


@pytest.mark.invariant
def test_a_named_input_that_selects_only_project_tests_is_reported():
    sources = {"backend/tests/test_new.py": HEAD + "(Path(__file__).parents[2] / 'docs/x.md', Path('../LICENSE'))"}
    narrow = MAP | {"backend": {"backend/": "code"}}
    assert light_inputs(scan(sources), narrow) == ["LICENSE"]   # docs/x.md is not a file


@pytest.mark.invariant
def test_a_missing_upgrade_import_is_reported():
    app = {"backend/app/upgrade_new.py": "from app.services import top\ndef later():\n    import app.services.late\n",
           "backend/app/services/top.py": "import app.services.under\n", "backend/app/services/under.py": "", "backend/app/services/late.py": "",
           "backend/app/services/deep.py": "", "backend/app/services/far.py": ""}
    app["backend/app/services/late.py"] = "def more():\n    import app.services.far\n"   # not followed further
    tests = {"backend/tests/upgrade/test_new.py": "from tests.new_helper import x",
             "backend/tests/new_helper.py": "def x():\n    import app.services.deep\n"}
    assert uncovered_upgrade_imports(app, tests, MAP) == [
        "backend/app/services/deep.py", "backend/app/services/late.py", "backend/app/services/top.py",
        "backend/app/services/under.py"]


# --- The repository ----------------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def found():
    return scan(TESTS)


@pytest.mark.invariant
def test_every_test_that_reads_outside_backend_is_project_wide(found):
    assert unlisted(found, MAP["project_wide"]) == [], "add these to project_wide in scripts/ci/backend_areas.json"
    # The four readers of #2800's review: the audit must see them, three of them through a helper.
    # (test_backend_areas.py holds that they and the constants check run in both reduced modes.)
    readers = {file for file, paths in found.items() if paths}
    assert {f"backend/tests/upgrade/test_{name}.py" for name in (
        "database_startup", "home_startup", "reference_startup", "recovery_contract")} <= readers


@pytest.mark.invariant
def test_every_named_input_selects_the_tests_that_read_it(found):
    assert light_inputs(found, MAP) == [], "add these to backend in scripts/ci/backend_areas.json"


@pytest.mark.invariant
def test_the_upgrade_list_covers_the_upgrade_imports():
    assert uncovered_upgrade_imports(_sources("app"), TESTS, MAP) == [], (
        "add these to upgrade in scripts/ci/backend_areas.json")
