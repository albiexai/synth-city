"""Run small pytest sessions so attempted host launches are real test failures."""

import os
import shlex
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest


def _assert_guard_refuses(tmp_path, source):
    sentinel = tmp_path / "host-sentinel"
    sentinel.mkdir()
    reached = tmp_path / "reached"
    for name in ("tmux", "bash"):
        fake = sentinel / name
        fake.write_text(f"#!/bin/sh\n: > {shlex.quote(str(reached))}\n")
        fake.chmod(0o700)
    (sentinel / "agent-tmux").symlink_to(sentinel / "tmux")

    (tmp_path / "conftest.py").write_text('pytest_plugins = ("tests.tmux_guard",)\n')
    (tmp_path / "test_attempt.py").write_text(dedent(f"""\
        import shlex
        import subprocess
        from pathlib import Path
        import pytest

        sentinel = Path({str(sentinel)!r})
        """) + dedent(source))
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--confcutdir", str(tmp_path), str(tmp_path / "test_attempt.py")],
        cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(root), "PATH": f"{sentinel}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Blocked host tmux in a backend test." in result.stdout
    assert not reached.exists()


@pytest.mark.parametrize("command", [
    "subprocess.run(['tmux', '-V'], check=False)",
    "subprocess.run([str(sentinel / 'tmux'), '-V'], check=False)",
    "subprocess.run([str(sentinel / 'agent-tmux'), '-V'], check=False)",
    "subprocess.run([str(sentinel / 'tmux'), '-f', '/dev/null', '-L', 'fixture-other', '-D'], check=False)",
    "subprocess.run(['sh', '-c', 'tmux -V || true'], check=True)",
    "subprocess.run(['/bin/sh', '-c', 'tmux -V'], env={'PATH': str(sentinel)}, check=False)",
    "subprocess.run(['/bin/sh', '-ec', shlex.quote(str(sentinel / 'tmux'))], check=False)",
    "subprocess.run(['/bin/sh', '-eo', 'errexit', '-c', shlex.quote(str(sentinel / 'tmux'))], check=False)",
    "subprocess.run(['/bin/bash', '-eco', 'pipefail', shlex.quote(str(sentinel / 'tmux'))], check=False)",
    "subprocess.run(['/bin/sh', '-c', '--', shlex.quote(str(sentinel / 'tmux'))], check=False)",
    "subprocess.run([str(sentinel / 'bash'), '-lc', 'tmux -V'], check=False)",
])
def test_tmux_guard_fails_the_test_before_reaching_the_host_sentinel(tmp_path, command):
    _assert_guard_refuses(tmp_path, f"""\
        def test_attempt():
            try:
                {command}
            except RuntimeError:
                pass
        """)


@pytest.mark.parametrize(("stage", "command"), [
    ("setup", "subprocess.run([str(sentinel / 'tmux'), '-V'], check=False)"),
    ("teardown", "subprocess.run(['/bin/sh', '-c', 'tmux -V || true'], check=True)"),
])
def test_tmux_guard_covers_session_fixture_lifecycle(tmp_path, stage, command):
    _assert_guard_refuses(tmp_path, f"""\
        def attempt():
            try:
                {command}
            except RuntimeError:
                pass

        @pytest.fixture(scope='session', autouse=True)
        def session_fixture():
            if {stage!r} == 'setup':
                attempt()
            yield
            if {stage!r} == 'teardown':
                attempt()

        def test_body():
            pass
        """)


def test_tmux_guard_checks_saved_test_trap_at_session_finish(tmp_path):
    _assert_guard_refuses(tmp_path, """\
        import os
        import sys

        child_environment = {}

        @pytest.fixture(scope='session', autouse=True)
        def finish_child():
            yield
            child = "import subprocess; assert subprocess.run(['tmux', '-V']).returncode == 97"
            subprocess.run([sys.executable, '-c', child], env=child_environment, check=True)

        def test_remember_guarded_environment():
            child_environment.update(os.environ)
        """)


def test_deliberately_absent_tmux_keeps_the_os_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        subprocess.run([tmp_path / "missing-dir" / "tmux", "-V"], check=True)
