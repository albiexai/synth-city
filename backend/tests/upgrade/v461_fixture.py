"""A database whose work items were made by the real v4.6.1 dispatch code, and what each later start made of them."""
from contextlib import closing
from dataclasses import dataclass
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile

BACKEND = Path(__file__).resolve().parents[2]
V461_SOURCE_SHA = "8e44231c03d2fecc4cd27b6b03df20092c08da99"


@dataclass(frozen=True)
class V461Starts:
    items: dict[str, int]
    v461: Path  # as v4.6.1 left it
    upgraded: Path  # after the first start of the current version
    again: Path  # after its second start
    downgraded: Path  # after more work of both versions, v4.6.1 last
    upgraded_again: Path


def build_v461_starts(root: Path) -> V461Starts:
    old = root / "v4.6.1"
    archive = subprocess.check_output(["git", "archive", V461_SOURCE_SHA, "backend/app", "backend/mcp_shim"],
                                      cwd=BACKEND.parent)
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        bundle.extractall(old, filter="data")
    work = root / "work"
    (work / "home").mkdir(parents=True)

    def run(source: Path, step: str, name: str) -> Path:
        # No inherited environment: no credential, database address or live instance reaches the child.
        result = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).with_name("v461_seed.py")), step], cwd=work, text=True,
            env={"HOME": str(work / "home"), "PATH": str(root / "no-binaries"), "PYTHONPATH": str(source),
                 "LANG": "C.UTF-8"}, capture_output=True, timeout=120)
        assert result.returncode == 0, f"{step}:\n{result.stderr[-5000:]}"
        with closing(sqlite3.connect(work / "synth_city.db")) as live, closing(
                sqlite3.connect(root / f"{name}.db")) as copy:
            live.backup(copy)
            assert copy.execute("PRAGMA integrity_check").fetchall() == [("ok",)], step
        return root / f"{name}.db"

    v461 = run(old / "backend", "first", "v461")
    upgraded, again = run(BACKEND, "start", "upgraded"), run(BACKEND, "start", "again")
    run(BACKEND, "prepare", "prepared")
    return V461Starts(
        json.loads((work / "items.json").read_text()), v461, upgraded, again,
        run(old / "backend", "downgrade", "downgraded"), run(BACKEND, "start", "upgraded_again"))
