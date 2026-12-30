#!/usr/bin/env python3
"""Fail when a go.mod outside the WhatsApp connector lists its GPL-bound modules.

The connector is a separate program under GPL-3.0 because of these modules. The
rest of the repository is under the MIT License. Standard library only.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

MODULES = ("go.mau.fi/libsignal", "go.mau.fi/whatsmeow")
CONNECTOR = "clients/whatsapp/"
# The trial program. #2772 deletes it, and this exception goes with it.
EXCEPTION = "scripts/spikes/whatsapp/go.mod"


def listed(text: str) -> list[str]:
    """The named modules that a go.mod lists, comments aside."""
    words = [word.strip('"`') for line in text.splitlines() for word in line.split("//")[0].split()]
    return [module for module in MODULES if any(w == module or w.startswith(module + "/") for w in words)]


def tracked_go_mods(root: Path) -> list[str]:
    command = ["git", "-C", str(root), "ls-files", "-z", "--", "go.mod", "*/go.mod"]
    output = subprocess.run(command, check=True, capture_output=True, text=True).stdout
    return [name for name in output.split("\0") if name]


def problems(root: Path, names: list[str]) -> list[str]:
    found = []
    if EXCEPTION not in names:
        found.append(f"{EXCEPTION} does not exist: remove the exception from scripts/ci/go_licences.py")
    for name in names:
        if name.startswith(CONNECTOR) or name == EXCEPTION:
            continue
        for module in listed((root / name).read_text(encoding="utf-8")):
            found.append(f"{name} lists {module}: only {CONNECTOR} may (GPL-3.0)")
    return found


def main(root: Path = Path(__file__).resolve().parents[2]) -> int:
    found = problems(root, tracked_go_mods(root))
    for line in found:
        print(line)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
