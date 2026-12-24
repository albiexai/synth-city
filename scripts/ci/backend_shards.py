#!/usr/bin/env python3
"""Split the backend test files into balanced shards (#959).

Whole files go to shards, largest weight first, each to the currently lightest shard. The weights are seconds
per file from the hosted JUnit timings (``backend_shard_weights.json``). A file with no weight gets the median
weight, so a new test file is always selected by exactly one shard and none can be left out. The plan depends
only on the file list and the weights, so every shard computes the same plan.

    python scripts/ci/backend_shards.py --shard 2 --of 4      # prints the test files of shard 2, one per line
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "backend" / "tests"
WEIGHTS = Path(__file__).with_name("backend_shard_weights.json")
# The files pytest collects by default, and the one file the backend job already ignores.
PATTERNS = ("test_*.py", "*_test.py")
IGNORED = ("tests/test_cc_bridge_real_sudo.py",)


def test_files(tests: Path = TESTS) -> list[str]:
    """Test file paths relative to ``backend``, sorted, without the ignored ones."""
    base = tests.parent
    found = {
        path.relative_to(base).as_posix()
        for path in tests.rglob("*.py")
        if any(fnmatch.fnmatch(path.name, pattern) for pattern in PATTERNS)
        and "__pycache__" not in path.parts
    }
    return sorted(found - set(IGNORED))


def load_weights(path: Path = WEIGHTS) -> dict[str, float]:
    return {name: float(seconds) for name, seconds in json.loads(path.read_text(encoding="utf-8")).items()}


def plan(files: list[str], weights: dict[str, float], count: int) -> list[list[str]]:
    """``count`` lists of files; every file is in exactly one list."""
    if count < 1:
        raise ValueError("the shard count must be at least 1")
    known = [weights[name] for name in files if name in weights]
    default = statistics.median(known) if known else 1.0
    ordered = sorted(files, key=lambda name: (-weights.get(name, default), name))
    shards: list[list[str]] = [[] for _ in range(count)]
    loads = [0.0] * count
    for name in ordered:
        lightest = min(range(count), key=lambda index: (loads[index], index))
        shards[lightest].append(name)
        loads[lightest] += weights.get(name, default)
    return [sorted(shard) for shard in shards]


def apply(files: list[str], selection: str, count: int = 4) -> list[str]:
    """The files that the selection of ``backend_areas.py`` keeps. Without a usable one: all of them."""
    try:
        data = json.loads(selection)
        mode, wide = data["mode"], data["project_wide"]
        if mode not in ("project", "backend") or not isinstance(wide, list):
            return files
        listed = {name for name in files
                  if any(name.startswith(entry) if entry.endswith("/") else name == entry for entry in wide)}
        if not listed:   # no project-wide test is known: the list cannot be used
            return files
        kept = [name for name in files
                if name in listed or (mode == "backend" and not name.startswith("tests/upgrade/"))]
    except (ValueError, TypeError, KeyError, AttributeError):
        return files
    return kept if len(kept) >= count else files   # an empty shard would make pytest run everything


def report(files: list[str], selection: str) -> str:
    """What a run leaves out, and why, for the job summary."""
    left_out = sorted(set(files) - set(apply(files, selection)))
    if not left_out:
        return "Backend tests: the full suite runs.\n"
    reasons = "; ".join(json.loads(selection).get("reasons", []))
    listed = "".join(f"- `{name}`\n" for name in left_out)
    return f"Backend tests: {len(left_out)} of {len(files)} test files are left out. Reason: {reasons}.\n\n{listed}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shard", type=int, help="1-based shard number")
    parser.add_argument("--of", type=int, default=4, dest="count", help="number of shards")
    parser.add_argument("--tests", type=Path, default=TESTS, help="the tests folder of the tree under test")
    parser.add_argument("--selection", default="", help="the output of backend_areas.py")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--list", action="store_true", help="print what the full collection must collect")
    output.add_argument("--report", action="store_true", help="print what is left out")
    args = parser.parse_args(argv)
    files = test_files(args.tests)
    selected = apply(files, args.selection, args.count)
    if args.report:
        print(report(files, args.selection), end="")
    elif args.list:
        # The full suite stays "pytest tests", which needs no file list.
        print("\n".join(selected if len(selected) < len(files) else ["tests"]))
    else:
        if args.shard is None or not 1 <= args.shard <= args.count:
            parser.error("--shard must be between 1 and --of")
        for name in plan(selected, load_weights(), args.count)[args.shard - 1]:
            print(name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
