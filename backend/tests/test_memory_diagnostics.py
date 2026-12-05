import asyncio
import json
import stat
import tracemalloc

import httpx
import pytest

from app.config import Settings, settings
from app.main import app
from app.services import memory_diagnostics as diagnostics


@pytest.mark.asyncio
async def test_diagnostics_default_off_and_collect_only_when_enabled(tmp_path, monkeypatch):
    log = tmp_path / "memory-diagnostics.jsonl"
    monkeypatch.setattr(diagnostics, "diagnostic_log_path", lambda: log)
    monkeypatch.delenv("MEMORY_DIAGNOSTICS_ENABLED", raising=False)
    monkeypatch.delenv("MEMORY_DIAGNOSTICS_INTERVAL_SECONDS", raising=False)
    defaults = Settings(_env_file=None)
    assert defaults.memory_diagnostics_enabled is False
    assert defaults.memory_diagnostics_interval_seconds == 600

    tracing_before = tracemalloc.is_tracing()
    async with diagnostics.memory_diagnostics(enabled=False, interval_seconds=1):
        assert tracemalloc.is_tracing() is tracing_before
    assert not log.exists()

    sample_written = asyncio.Event()
    loop = asyncio.get_running_loop()
    append_sample = diagnostics._append_sample

    def signal_after_write(path, sample):
        append_sample(path, sample)
        loop.call_soon_threadsafe(sample_written.set)

    monkeypatch.setattr(diagnostics, "_append_sample", signal_after_write)
    async with diagnostics.memory_diagnostics(enabled=True, interval_seconds=1):
        assert tracemalloc.is_tracing()
        await asyncio.wait_for(sample_written.wait(), timeout=10)
    assert tracemalloc.is_tracing() is tracing_before
    assert len(log.read_bytes().splitlines()) == 1


def test_snapshot_reports_largest_growth_without_values_or_private_filenames(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "status").write_text("VmRSS:\t123 kB\n")
    (proc / "cgroup").write_text("0::/services/controller\n")
    cgroups = tmp_path / "cgroups"
    service = cgroups / "services" / "controller"
    service.mkdir(parents=True)
    (service / "memory.current").write_text("500000")
    monkeypatch.setattr(diagnostics, "_PROC", proc)
    monkeypatch.setattr(diagnostics, "_CGROUPS", cgroups)

    secret = "sample-secret-that-must-never-be-reported"
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    source = trusted / "allocations.py"
    source.write_text("\n".join(f"allocation_{size} = bytearray({size})" for size in range(9000, 9025)))
    monkeypatch.setattr(diagnostics, "_SOURCE_ROOTS", ((trusted, "app"),))
    known_code = compile(source.read_text(), str(source), "exec")
    unknown_code = compile("allocation = bytearray(100_000) + secret.encode()", secret + ".py", "exec")

    tracing_before = tracemalloc.is_tracing()
    if not tracing_before:
        tracemalloc.start(1)
    try:
        before = tracemalloc.take_snapshot()
        allocations = {"secret": secret}
        exec(known_code, allocations)
        exec(unknown_code, allocations)
        after = tracemalloc.take_snapshot()
        sample = diagnostics._sample(before, after)
        (service / "memory.peak").write_text("700000")
        sample_with_peak = diagnostics._sample(before, after)
    finally:
        if not tracing_before:
            tracemalloc.stop()

    assert sample.keys() == {
        "sampled_at", "rss_bytes", "cgroup_memory_current_bytes", "cgroup_memory_peak_bytes", "allocations",
    }
    assert sample["rss_bytes"] == 123 * 1024
    assert sample["cgroup_memory_current_bytes"] == 500000
    assert sample["cgroup_memory_peak_bytes"] is None
    assert sample_with_peak["cgroup_memory_peak_bytes"] == 700000
    assert sample["sampled_at"].endswith("+00:00")
    sites = sample["allocations"]
    assert len(sites) == 20
    assert {site["filename"] for site in sites} == {"<unknown>", "app/allocations.py"}
    assert sites[0]["filename"] == "<unknown>" and sites[0]["lineno"] == 1
    assert all(site.keys() == {"filename", "lineno", "size_diff_bytes", "count_diff"} for site in sites)
    sizes = [site["size_diff_bytes"] for site in sites]
    assert sizes == sorted(sizes, reverse=True)
    assert all(size > 0 for size in sizes)
    serialized = json.dumps(sample)
    assert secret not in serialized and str(tmp_path) not in serialized


def test_json_lines_rotate_at_the_cap_and_retain_the_latest_samples(tmp_path, monkeypatch):
    log = tmp_path / "state" / "memory-diagnostics.jsonl"
    monkeypatch.setattr(diagnostics, "diagnostic_log_path", lambda: log)
    monkeypatch.setattr(diagnostics, "MAX_LOG_BYTES", 100)

    for sequence in range(20):
        diagnostics._append_sample(log, {"sequence": sequence})

    backup = log.with_suffix(".jsonl.1")
    assert set(log.parent.iterdir()) == {log, backup}
    assert all(path.stat().st_size <= diagnostics.MAX_LOG_BYTES for path in (log, backup))
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in (log, backup))
    rows = [json.loads(line)["sequence"] for line in diagnostics.read_diagnostic_samples().splitlines()]
    assert rows == list(range(rows[0], 20))
    assert 0 < rows[0] < rows[-1]


@pytest.mark.asyncio
async def test_read_requires_operator_and_serves_only_private_diagnostic_files(tmp_path, monkeypatch):
    log = tmp_path / "memory-diagnostics.jsonl"
    monkeypatch.setattr(diagnostics, "diagnostic_log_path", lambda: log)
    diagnostics._append_sample(log, {"rss_bytes": 1000})
    outside = tmp_path / "private.txt"
    outside.write_bytes(b"private-setting\n")
    outside.chmod(0o600)
    backup = log.with_suffix(".jsonl.1")
    backup.symlink_to(outside)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        path = "/api/v1/health/memory-diagnostics"
        token = {"X-Synth-City-Operator-Token": "operator-for-this-test"}
        monkeypatch.setattr(settings, "operator_token", "")
        assert (await client.get(path, headers=token)).status_code == 503
        monkeypatch.setattr(settings, "operator_token", token["X-Synth-City-Operator-Token"])
        assert (await client.get(path)).status_code == 401
        assert (await client.get(path, headers={"X-Synth-City-Operator-Token": "wrong"})).status_code == 401
        response = await client.get(path, headers=token)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-type"] == "application/x-ndjson"
        assert response.content == b'{"rss_bytes":1000}\n'
        log.chmod(0o644)
        assert (await client.get(path, headers=token)).content == b""
