"""A test run never uses the Git repository of its environment (#3621)."""
import os
import subprocess
import sys
from pathlib import Path

CHILD = """
import os, subprocess

def test_child():
    subprocess.run(["git", "init", "-q"], check=True)
    assert os.path.isfile(".git/config")
    assert not [name for name in os.environ["REMOVED"].split() if name in os.environ]
"""


def test_a_test_run_leaves_the_environment_repository_alone(tmp_path):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}

    def git(cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout

    other, linked, own = tmp_path / "other", tmp_path / "linked", tmp_path / "own"
    git(tmp_path, "init", "-q", str(other))
    git(other, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "one")
    git(other, "worktree", "add", "-q", str(linked))  # a linked worktree, as a factory workspace is
    before = (other / ".git" / "config").read_bytes()
    names = git(tmp_path, "rev-parse", "--local-env-vars").split()  # each name git calls repository-local
    own.mkdir()
    (own / "test_child.py").write_text(CHILD)
    pointed = dict.fromkeys(names, str(tmp_path / "unused")) | {
        "GIT_DIR": str(other / ".git" / "worktrees" / "linked"), "GIT_COMMON_DIR": str(other / ".git"),
        "GIT_WORK_TREE": str(linked), "GIT_CONFIG_COUNT": "0", "GIT_CONFIG_PARAMETERS": "",
    }

    child = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "tests.conftest", "-p", "no:cacheprovider", "-c", os.devnull,
         "--rootdir", ".", "test_child.py"], cwd=own, capture_output=True, text=True, timeout=120,
        env=env | pointed | {"PYTHONPATH": str(Path(__file__).parents[1]), "REMOVED": " ".join(names)})

    assert (other / ".git" / "config").read_bytes() == before
    assert child.returncode == 0, child.stdout[-2000:] + child.stderr[-2000:]
