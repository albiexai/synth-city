"""pytest plugin: record the final outcome of every test that ran, one line per node id (#1013).

The sharded backend job loads it with ``-p tests.ci_shard_identity --identity-out=<file>``. The gate compares
these executed identities with the collected ones, so a test that was collected but never ran, or ran twice,
is noticed. Each line is a JSON object: ``{"id": <node id>, "outcome": <outcome>, "runs": <int>}``. The outcome
is the worst of the setup, call and teardown reports: error, failed, xpassed, xfailed, skipped, passed.
A failed report also records its concise pytest exception message as ``failure_signature`` when available.

With several processes (``pytest -n``, #2781) only the controller writes the file, from the reports of its
workers.

Two failures make the run exit 3. The shard step and the gate refuse 3, so no known-flake entry can hide them:

* A worker dies, also when xdist replaces it and no test is left to report.
* A run guard of the test tree fails (stray processes, the real HOME, the host tmux), in any process. A guard
  sets the exit status 1, which a test failure also sets, and xdist drops the status of a worker.
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import tempfile
from pathlib import Path

import pytest

_RANK = {"passed": 1, "skipped": 2, "xfailed": 3, "xpassed": 4, "failed": 5, "error": 6}
_records: dict[str, dict] = {}
_crashed: list[str] = []      # controller: workers that went down with an error
_guard_dir: str | None = None # controller: where workers report a failed run guard
_guard_output = ""            # worker: what its run guards printed


def pytest_addoption(parser):
    parser.addoption("--identity-out", action="store", default=None,
                     help="write one JSON line per executed test (node id, final outcome, run count)")


def _phase_outcome(report) -> str:
    if report.failed:
        return "failed" if report.when == "call" else "error"
    if report.skipped:
        return "xfailed" if hasattr(report, "wasxfail") else "skipped"
    return "xpassed" if report.when == "call" and hasattr(report, "wasxfail") else "passed"


def pytest_runtest_logreport(report):
    record = _records.setdefault(report.nodeid, {"outcome": "passed", "runs": 0})
    if report.when == "setup":
        record["runs"] += 1
    outcome = _phase_outcome(report)
    if _RANK[outcome] > _RANK[record["outcome"]]:
        record["outcome"] = outcome
        if report.failed:
            record.pop("failure_signature", None)
            crash = getattr(report.longrepr, "reprcrash", None)
            message = getattr(crash, "message", None)
            if isinstance(message, str) and message.strip():
                record["failure_signature"] = message.strip()


@pytest.hookimpl(optionalhook=True)   # an xdist hook; a tree without xdist still loads this plugin
def pytest_configure_node(node):
    global _guard_dir
    _guard_dir = _guard_dir or tempfile.mkdtemp(prefix="shard-guards-")
    node.workerinput["guard_dir"] = _guard_dir


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    if error:
        _crashed.append(f"{node.gateway.id}: {error}")


@pytest.hookimpl(wrapper=True)
def pytest_sessionfinish(session):
    global _guard_output
    # Clear the status of the tests, so that a status after all hooks (pytest_unconfigure) is a guard's.
    session.config._shard_exit, session.exitstatus = session.exitstatus, 0
    if hasattr(session.config, "workerinput"):
        printed = io.StringIO()   # the guards print their reason; a worker's output is otherwise lost
        with contextlib.redirect_stdout(printed):
            result = yield
        _guard_output = printed.getvalue()
        return result
    path = session.config.getoption("--identity-out")
    if path:
        with open(path, "w", encoding="utf-8") as handle:
            for node_id in sorted(_records):
                handle.write(json.dumps({"id": node_id, **_records[node_id]}) + "\n")
    return (yield)


def pytest_sessionstart(session):
    session.config._shard_session = session


def pytest_unconfigure(config):
    """Runs after every ``pytest_sessionfinish``; an exit status set here is still the process's."""
    session = getattr(config, "_shard_session", None)
    if session is None or not hasattr(config, "_shard_exit"):
        return
    guard_failed = bool(session.exitstatus)
    session.exitstatus = config._shard_exit
    worker = getattr(config, "workerinput", None)
    if worker is not None:
        if guard_failed and "guard_dir" in worker:
            message = _guard_output.strip() or "a run guard of the test tree failed"
            Path(worker["guard_dir"], worker["workerid"]).write_text(message, encoding="utf-8")
        return
    if _guard_dir is not None:
        for report in sorted(Path(_guard_dir).iterdir()):
            print(f"worker {report.name}: {report.read_text(encoding='utf-8')}")
            guard_failed = True
        shutil.rmtree(_guard_dir, ignore_errors=True)
    if _crashed:
        print("a test worker died: " + "; ".join(_crashed))
    if guard_failed or _crashed:
        session.exitstatus = 3
