"""Probe the shared Mail extension only inside the pinned isolated runtime."""
from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from app.services.providers.base import ProviderLaunchError, cli_search_path
from app.services.providers.omp_cli import OMP_BUN_VERSION, OMP_VERSION, isolated_omp_root, omp_trusted_extension

OMP_MAIL_CODE = "agent_mail_not_configured"
_RUNTIME_REQUIRED = f"oh-my-pi {OMP_VERSION} and Bun {OMP_BUN_VERSION} are required for Agent Mail"
_PROBE_FAILED = "oh-my-pi Agent Mail runtime prerequisites are not ready"


def _probe(root: Path, omp: str, bun: str) -> str | None:
    from app.services.agent_mail_install_service import shim_path

    entry = omp_trusted_extension()
    probe = entry.with_name("omp-readiness.ts")
    if not all(path.is_file() for path in (probe, entry, Path(shim_path()))):
        return "oh-my-pi Agent Mail extension assets are missing"
    env = {
        "PATH": os.pathsep.join((str(Path(bun).parent), str(Path(omp).parent), "/usr/bin", "/bin")),
        "HOME": str(root), "LANG": "C.UTF-8", "OMP_SKIP_SETUP": "1",
        "PI_CODING_AGENT_DIR": str(root / ".synth-city-omp-readiness"),
    }

    def run(*argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(argv, env=env, cwd=root, capture_output=True, timeout=5, check=False)

    try:
        for binary, version in ((bun, OMP_BUN_VERSION), (omp, f"omp/{OMP_VERSION}")):
            result = run(binary, "--version")
            if result.returncode or result.stdout.strip() != version.encode():
                return _RUNTIME_REQUIRED
        python = run(sys.executable, "-I", "-c", "import mcp, httpx")
        extension = run(bun, "--no-env-file", str(probe))
        if python.returncode or extension.returncode or extension.stdout != b"ready":
            return _PROBE_FAILED
    except (OSError, subprocess.SubprocessError):
        return _PROBE_FAILED
    return None


@lru_cache(maxsize=4)
def _cached_probe(root: Path, omp: str, bun: str, _time_bucket: int) -> str | None:
    return _probe(root, omp, bun)


def omp_mail_runtime(*, fresh: bool = False) -> tuple[str, str]:
    from app.config import settings

    root = isolated_omp_root()
    if not settings.mail_capability_tokens_required:
        raise ProviderLaunchError("oh-my-pi Agent Mail requires capability tokens", OMP_MAIL_CODE)
    omp = shutil.which("omp", path=cli_search_path())
    bun = shutil.which("bun", path=cli_search_path())
    if not omp or not bun:
        raise ProviderLaunchError(_RUNTIME_REQUIRED, OMP_MAIL_CODE)
    reason = _probe(root, omp, bun) if fresh else _cached_probe(root, omp, bun, int(time.monotonic() // 30))
    if reason:
        raise ProviderLaunchError(reason, OMP_MAIL_CODE)
    return omp, bun


def omp_mail_readiness() -> tuple[bool, str | None]:
    try:
        omp_mail_runtime()
    except ProviderLaunchError as exc:
        return False, str(exc)
    return True, None
