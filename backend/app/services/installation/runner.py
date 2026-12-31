"""Populate the process installation cache from periodic and on-demand checks."""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime

from app.config import settings
from app.database import AsyncSessionLocal
from app.services.host_sign_of_life import progress as loop_progress
from app.services.installation import engine
from app.services.installation.engine import CheckContext, CheckResult, run_checks
from app.services.installation.layout import LayoutResult, _layout_path, load_layout

logger = logging.getLogger(__name__)


def utc_now() -> datetime:
    return datetime.now(UTC)


class InstallationRunner:
    def __init__(self) -> None:
        self.layout: LayoutResult | None = None
        self._cache_layout_changed = False
        self._file_layout_declared = False
        self._lock = asyncio.Lock()

    def contributes_health(self) -> bool:
        if settings.test_instance:
            return False
        if self.layout is None:
            return self._file_layout_declared
        return self.layout.source == "file"

    def cached_checks(self, now: datetime | None = None) -> tuple[str, list[CheckResult]]:
        now = now or utc_now()
        cache = engine.check_cache
        state = cache.state(now)
        results = cache.results(now)
        if self._cache_layout_changed and state in {"fresh", "stale"}:
            return "stale", [
                row.model_copy(update={
                    "state": "unknown", "summary": "Layout changed since checks completed",
                    "evidence": {}, "fix": None,
                })
                for row in results
            ]
        return state, results

    async def _observe_layout_declaration(self) -> None:
        # Determine file participation before the full load can fail or time out.
        try:
            selected = settings.installation_layout_path or await asyncio.wait_for(
                asyncio.to_thread(_layout_path, None), timeout=10,
            )
            self._file_layout_declared = bool(selected)
        except Exception as error:
            logger.warning("Installation layout source could not be determined (%s)", type(error).__name__)

    async def refresh(self) -> list[CheckResult] | None:
        from app.services.operations_health_service import operations_health_service

        async with self._lock:
            if self.layout is None and not settings.test_instance:
                await self._observe_layout_declaration()
            try:
                layout, dotenv_readable = await asyncio.wait_for(
                    asyncio.gather(asyncio.to_thread(load_layout), asyncio.to_thread(os.access, ".env", os.R_OK)),
                    timeout=10,
                )
                if self.layout is not None and layout != self.layout:
                    self._cache_layout_changed = True
                self.layout = layout
                results = await run_checks(CheckContext(layout, settings, utc_now(), AsyncSessionLocal, dotenv_readable))
                engine.check_cache.store(results, utc_now())
                self._cache_layout_changed = False
                if not settings.test_instance:
                    await operations_health_service.record_installation_checks(results, enabled=layout.source == "file")
            except Exception as error:
                # A failed run leaves the previous observation to expire.
                logger.warning("Installation checks could not complete (%s)", type(error).__name__)
                return None
            return results

    async def run(self) -> None:
        while True:
            await self.refresh()
            loop_progress.completed("installation")
            await asyncio.sleep(settings.installation_check_interval_seconds)


installation_runner = InstallationRunner()


@asynccontextmanager
async def installation_runner_lifespan():
    task = asyncio.create_task(installation_runner.run(), name="installation-checks")
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
