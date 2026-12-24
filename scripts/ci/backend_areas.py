#!/usr/bin/env python3
"""Choose which backend tests a pull request runs (#2780).

Nothing runs this yet: the backend workflow uses it from #2797. That workflow must run this file, its map and
``docs_only.py`` from the pull request's BASE commit, so that a pull request cannot change its own selection.

It writes ``selection=<json>`` to $GITHUB_OUTPUT. The mode is ``project`` (only the project-wide tests),
``backend`` (everything but the upgrade tests) or ``all``. Every doubt gives ``all``. The lists are in
``backend_areas.json``. Standard library only: it runs before any setup step.
"""
from __future__ import annotations

import fnmatch
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import docs_only  # noqa: E402  (the sibling in the same base checkout)

MAP_PATH = Path(__file__).with_name("backend_areas.json")
AREAS = ("everything", "upgrade", "backend", "light")   # the first area that matches a path wins


def load_map() -> dict[str, dict[str, str]]:
    data = json.loads(MAP_PATH.read_text(encoding="utf-8"))
    for name in (*AREAS, "project_wide"):
        if not isinstance(data.get(name), dict) or not data[name]:
            raise ValueError(f"the map has no usable {name} list")   # everything runs
    return data


def matches(path: str, pattern: str) -> bool:
    if pattern.endswith("/"):
        return path.startswith(pattern)
    if "/" not in pattern and "/" in path:
        return False   # a pattern without a slash names root files only
    return fnmatch.fnmatchcase(path, pattern)


def area(path: str, areas: dict) -> str:
    name = path.rsplit("/", 1)[-1]
    # A file under backend/tests that is not a test file is shared by tests.
    if path.startswith("backend/tests/") and not (name.startswith("test_") and name.endswith(".py")):
        return "everything"
    for key in AREAS:
        if any(matches(path, pattern) for pattern in areas[key]):
            return key
    return "unknown"


def _result(mode: str, reasons: list[str], areas: dict | None = None) -> dict:
    return {"mode": mode, "reasons": reasons, "project_wide": sorted(areas["project_wide"]) if areas else []}


def select(files: list[dict], areas: dict) -> dict:
    if not files:
        return _result("all", ["the list of changed files is empty"], areas)
    found: dict[str, str] = {}
    for row in files:
        paths = [row.get("filename")]
        if row.get("previous_filename") is not None or row.get("status") in ("renamed", "copied"):
            paths.append(row.get("previous_filename"))
        if not all(isinstance(path, str) and path for path in paths):
            return _result("all", ["a changed file has no readable path"], areas)
        for path in paths:
            found.setdefault(area(path, areas), path)
    for key, text in (("everything", "changes what selects or runs the tests"), ("unknown", "is not in the map"),
                      ("upgrade", "is upgrade-relevant")):
        if key in found:
            return _result("all", [f"{found[key]} {text}"], areas)
    if "backend" in found:
        return _result("backend", [f"{found['backend']} is read by the backend tests; no upgrade-relevant file changed"],
                       areas)
    return _result("project", ["no changed file is under backend/ or read by the backend tests"], areas)


def decide() -> dict:
    if os.environ.get("GITHUB_EVENT_NAME") != "pull_request":
        return _result("all", ["this is not a pull request"])
    areas = load_map()
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as stream:
        pull = json.load(stream)["pull_request"]
    files = docs_only.pull_request_files(os.environ["GITHUB_REPOSITORY"], int(pull["number"]),
                                         os.environ.get("GITHUB_TOKEN", ""))
    unique = {row.get("filename") for row in files}
    if not len(unique) == len(files) == pull.get("changed_files") or len(files) >= docs_only.MAX_FILES:
        return _result("all", ["the list of changed files is incomplete or repeats a path"], areas)
    return select(files, areas)


def main() -> None:
    try:
        selection = decide()
    except Exception as exc:  # any doubt runs everything
        selection = _result("all", [f"the selection failed ({exc.__class__.__name__})"])
    print(f"Backend tests: {selection['mode']}. {'; '.join(selection['reasons'])}.")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        stream.write(f"selection={json.dumps(selection, separators=(',', ':'))}\n")


if __name__ == "__main__":
    main()
