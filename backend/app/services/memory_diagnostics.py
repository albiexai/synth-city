"""Opt-in controller memory samples for operator diagnosis."""

import asyncio
import json
import logging
import os
import stat
import sysconfig
import threading
import tracemalloc
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_LOG_BYTES = 1024 * 1024
_TOP_SITES = 20
_PROC = Path("/proc/self")
_CGROUPS = Path("/sys/fs/cgroup")
_PYTHON_PATHS = sysconfig.get_paths()
_SOURCE_ROOTS = (
    (Path(__file__).resolve().parents[1], "app"),
    (Path(_PYTHON_PATHS["purelib"]), "site-packages"),
    (Path(_PYTHON_PATHS["stdlib"]), "stdlib"),
)
_LOG_LOCK = threading.Lock()


def diagnostic_log_path() -> Path:
    return Path.home() / ".albiex-synth-city" / "memory-diagnostics.jsonl"


def _process_rss_bytes() -> int | None:
    try:
        for line in (_PROC / "status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _cgroup_path() -> Path | None:
    try:
        for line in (_PROC / "cgroup").read_text().splitlines():
            if line.startswith("0::/"):
                relative = Path(line.removeprefix("0::/"))
                if not relative.is_absolute() and ".." not in relative.parts:
                    return _CGROUPS / relative
    except OSError:
        pass
    return None


def _cgroup_bytes(directory: Path | None, name: str) -> int | None:
    if directory is not None:
        try:
            return int((directory / name).read_text())
        except (OSError, ValueError):
            pass
    return None


def _source_name(filename: str) -> str:
    # Compiled code can assign its own filename. Keep only real Python source
    # inside known code roots and omit the machine's absolute paths.
    path = Path(filename)
    if path.is_absolute() and path.suffix == ".py":
        try:
            path = path.resolve(strict=True)
            for root, label in _SOURCE_ROOTS:
                root = root.resolve()
                if path.is_relative_to(root) and path.is_file():
                    return f"{label}/{path.relative_to(root).as_posix()}"
        except (OSError, RuntimeError, ValueError):
            pass
    return "<unknown>"


def _sample(previous: tracemalloc.Snapshot, current: tracemalloc.Snapshot) -> dict:
    growing = (site for site in current.compare_to(previous, "lineno") if site.size_diff > 0)
    allocations = []
    for site in islice(growing, _TOP_SITES):
        frame = site.traceback[0]
        allocations.append({
            "filename": _source_name(frame.filename),
            "lineno": frame.lineno,
            "size_diff_bytes": site.size_diff,
            "count_diff": site.count_diff,
        })
    cgroup = _cgroup_path()
    return {
        "sampled_at": datetime.now(timezone.utc).isoformat(),
        "rss_bytes": _process_rss_bytes(),
        "cgroup_memory_current_bytes": _cgroup_bytes(cgroup, "memory.current"),
        "cgroup_memory_peak_bytes": _cgroup_bytes(cgroup, "memory.peak"),
        "allocations": allocations,
    }


@contextmanager
def _open_private(path: Path, flags: int):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise PermissionError("Diagnostic log is not a private regular file")
        yield fd, info.st_size
    finally:
        os.close(fd)


def _write_line(fd: int, size: int, line: bytes) -> None:
    try:
        if os.write(fd, line) != len(line):
            raise OSError("Incomplete memory diagnostic sample")
    except OSError:
        os.ftruncate(fd, size)
        raise


def _append_sample(path: Path, sample: dict) -> None:
    line = (json.dumps(sample, separators=(",", ":")) + "\n").encode()
    if len(line) > MAX_LOG_BYTES:
        raise ValueError("Memory diagnostic sample exceeds log cap")
    with _LOG_LOCK:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
        with _open_private(path, flags) as (fd, size):
            if size + len(line) <= MAX_LOG_BYTES:
                _write_line(fd, size, line)
                return
        path.replace(path.with_suffix(".jsonl.1"))
        with _open_private(path, flags) as (fd, size):
            _write_line(fd, size, line)


def read_diagnostic_samples() -> bytes:
    path = diagnostic_log_path()
    parts = []
    with _LOG_LOCK:
        for log in (path.with_suffix(".jsonl.1"), path):
            try:
                with _open_private(log, os.O_RDONLY) as (fd, size):
                    if 0 < size <= MAX_LOG_BYTES:
                        with open(fd, "rb", closefd=False) as reader:
                            data = reader.read(size)
                        complete, end, _ = data.rpartition(b"\n")
                        parts.extend((complete, end))
            except OSError:
                continue
    return b"".join(parts)


def _capture(path: Path, previous: tracemalloc.Snapshot | None) -> tracemalloc.Snapshot:
    current = tracemalloc.take_snapshot()
    if previous is not None:
        _append_sample(path, _sample(previous, current))
    return current


async def _collect(path: Path, interval_seconds: int, stop: asyncio.Event) -> None:
    previous = None
    while not stop.is_set():
        try:
            previous = await asyncio.to_thread(_capture, path, previous)
        except (OSError, RuntimeError, ValueError):
            logger.warning("Could not collect a memory diagnostic sample")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
        except TimeoutError:
            continue


@asynccontextmanager
async def memory_diagnostics(*, enabled: bool, interval_seconds: int):
    if not enabled:
        yield
        return

    path = diagnostic_log_path()
    stop = asyncio.Event()
    owns_tracer = not tracemalloc.is_tracing()
    if owns_tracer:
        tracemalloc.start(1)
    try:
        task = asyncio.create_task(_collect(path, interval_seconds, stop))
        try:
            yield
        finally:
            stop.set()
            await task
    finally:
        if owns_tracer:
            tracemalloc.stop()
