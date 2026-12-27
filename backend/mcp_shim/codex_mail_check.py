"""Prove that Codex, in a checkout, will start the factory's own Mail server. Runs as the agents' user.

It prints nothing. Only the exit code PROVEN allows the launch.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib

PROVEN = 10


def _read(*command: str) -> str:
    return subprocess.run(command, capture_output=True, text=True, timeout=20, check=True).stdout


def _trusted(checkout: str) -> bool:
    """Codex leaves out a repository's settings until its folder is trusted, so they could not be checked."""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    projects = tomllib.loads((home / "config.toml").read_text(encoding="utf-8")).get("projects", {})
    entry = projects.get(checkout)
    if not entry:  # Codex then uses the entry of the main repository.
        main = Path(_read("git", "rev-parse", "--path-format=absolute", "--git-common-dir").strip()).parent
        entry = projects.get(str(main), {})
    return entry.get("trust_level") == "trusted"


def main(argv: list[str]) -> int:
    try:
        checkout, name, expected_json, *options = argv
        os.chdir(checkout)
        expected = json.loads(expected_json)
        entry = json.loads(_read("codex", *options, "mcp", "get", name, "--json")) if _trusted(checkout) else {}
        return PROVEN if expected == {key: entry[key] for key in expected} else 1
    except Exception:
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
