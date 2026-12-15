"""Run small pytest sessions so attempted host launches are real test failures."""

import os
import shlex
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest


@pytest.mark.parametrize("command", [
    "subprocess.run(['tmux', '-V'], check=False)",
    "subprocess.run([str(sentinel / 'tmux'), '-V'], check=False)",
    "subprocess.run([str(sentinel / 'agent-tmux'), '-V'], check=False)",
    "subprocess.run(['sh', '-c', 'tmux -V || true'], check=True)",
    "subprocess.run(['/bin/sh', '-c', 'tmux -V'], env={'PATH': str(sentinel)}, check=False)",
])
def test_tmux_guard_fails_the_test_before_reaching_the_host_sentinel(tmp_path, command):
    sentinel = tmp_path / "host-sentinel"
    sentinel.mkdir()
    reached = tmp_path / "reached"
    fake = sentinel / "tmux"
    fake.write_text(f"#!/bin/sh\n: > {shlex.quote(str(reached))}\n")
    fake.chmod(0o700)
    (sentinel / "agent-tmux").symlink_to(fake)

    (tmp_path / "conftest.py").write_text("from tests.tmux_guard import isolate_host_tmux\n")
    (tmp_path / "test_attempt.py").write_text(dedent(f"""\
        import subprocess
        from pathlib import Path

        def test_attempt():
            sentinel = Path({str(sentinel)!r})
            try:
                {command}
            except RuntimeError:
                pass
        """))
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--confcutdir", str(tmp_path), str(tmp_path / "test_attempt.py")],
        cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(root), "PATH": f"{sentinel}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Blocked host tmux in a backend test." in result.stdout
    assert not reached.exists()


def test_deliberately_absent_tmux_keeps_the_os_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        subprocess.run([tmp_path / "missing-dir" / "tmux", "-V"], check=True)
