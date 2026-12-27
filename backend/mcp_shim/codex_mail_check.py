"""Prove that Codex, in a checkout, will start the factory's own Mail server. Runs as the agents' user.

It prints nothing. Only the exit code PROVEN allows the launch. With "start", it becomes the Codex it has checked.
"""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tomllib

PROVEN = 10


def _read(*command: str, **options) -> str:
    return subprocess.run(command, input="", capture_output=True, text=True, timeout=20, check=True, **options).stdout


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
        checkout, name, expected_json, action, *command = argv
        os.chdir(checkout)
        expected = json.loads(expected_json)
        if not _trusted(checkout):
            return 1
        program = os.path.abspath(shutil.which(command[0]))
        # Python can add LC_CTYPE to its own environment. Codex gets the one that this process was given.
        env = dict(item.split(b"=", 1) for item in Path("/proc/self/environ").read_bytes().split(b"\0") if item)
        options = [part for pair in zip(command, command[1:]) if pair[0] == "--config" for part in pair]
        entry = json.loads(_read(command[0], *options, "mcp", "get", name, "--json", executable=program, env=env))
        if expected != {key: entry[key] for key in expected}:
            return 1
        if action == "start":
            for ignored in (signal.SIGPIPE, signal.SIGXFSZ):  # by Python; Codex would inherit that
                signal.signal(ignored, signal.SIG_DFL)
            os.execve(program, command, env)
        return PROVEN
    except Exception:
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
