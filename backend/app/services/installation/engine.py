"""Run independent checks concurrently and preserve the freshness of their results."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import AsyncContextManager, Literal, Protocol, TypeVar, cast

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, settings
from app.services.installation.checks import register as register, registered_checks
from app.services.installation.layout import LayoutResult, Mode

State = Literal["pass", "warn", "fail", "unknown"]
Severity = Literal["required", "recommended"]
CHECK_TIMEOUT_SECONDS = 30
NOT_MEASURABLE = "not_measurable"
T = TypeVar("T")


class Fix(BaseModel):
    kind: Literal["command", "action", "info"]
    text: str
    action_id: str | None = None


class CheckResult(BaseModel):
    id: str
    subject: str | None
    area: str
    severity: Severity
    state: State
    summary: str
    evidence: dict[str, str]
    fix: Fix | None
    checked_at: datetime

    @property
    def observation_failed(self) -> bool:
        return self.state == "unknown" and self.evidence.get("observation") != NOT_MEASURABLE


@dataclass
class CheckContext:
    layout: LayoutResult
    settings: Settings
    now: datetime
    session_factory: Callable[[], AsyncContextManager[AsyncSession]] | None
    dotenv_readable: bool
    host_policy_unknown: bool = False  # True: the stored host settings are not in use, so their limits are not known
    _scope_reads: dict[tuple[int, str], object] = field(default_factory=dict, init=False, repr=False, compare=False)
    _scope_read_locks: dict[tuple[int, str], asyncio.Lock] = field(
        default_factory=dict, init=False, repr=False, compare=False,
    )

    async def read_once(self, scope_id: int, operation: str, read: Callable[[], Awaitable[T]]) -> T:
        """Share a scope's observation across concurrent checks in this run."""
        key = (scope_id, operation)
        async with self._scope_read_locks.setdefault(key, asyncio.Lock()):
            if key not in self._scope_reads:
                self._scope_reads[key] = await read()
            return cast(T, self._scope_reads[key])


class Check(Protocol):
    id: str
    area: str
    modes: frozenset[Mode]
    depends_on_fields: frozenset[str]

    def severity(self, ctx: CheckContext) -> Severity: ...

    async def run(self, ctx: CheckContext) -> list[CheckResult]: ...


async def _run_check(ctx: CheckContext, check: Check) -> list[CheckResult]:
    severity: Severity = "required"
    try:
        severity = check.severity(ctx)
        errors = [
            error for error in ctx.layout.errors
            if error.split(":", 1)[0] in check.depends_on_fields
            or (error.startswith("layout:") and check.depends_on_fields)
        ]
        if errors:
            summary = "Layout information is unavailable"
            evidence = {"layout": ", ".join(errors)}
        else:
            async with asyncio.timeout(CHECK_TIMEOUT_SECONDS):
                return await check.run(ctx)
    except Exception as exc:
        summary = "Check could not complete"
        evidence = {"error": type(exc).__name__}

    return [CheckResult(
        id=check.id, subject=None, area=check.area, severity=severity, state="unknown",
        summary=summary, evidence=evidence, fix=None, checked_at=ctx.now,
    )]


async def _run_checks(
    ctx: CheckContext, registry: Sequence[Check], *, ids: set[str] | None = None,
) -> list[CheckResult]:
    results = await asyncio.gather(*(
        _run_check(ctx, check) for check in registry
        if ctx.layout.layout.mode in check.modes and (ids is None or check.id in ids)
    ))
    return [result for rows in results for result in rows]


async def run_checks(ctx: CheckContext, *, ids: set[str] | None = None) -> list[CheckResult]:
    return await _run_checks(ctx, registered_checks(), ids=ids)


class CheckCache:
    def __init__(self, interval_seconds: int, started_at: datetime):
        self._freshness = timedelta(seconds=2 * interval_seconds)
        self._started_at = started_at
        self._checked_at: datetime | None = None
        self._results: list[CheckResult] = []

    def store(self, results: list[CheckResult], now: datetime) -> None:
        self._results = [result.model_copy(deep=True) for result in results]
        self._checked_at = now

    def results(self, now: datetime) -> list[CheckResult]:
        update = dict(state="unknown", summary="stale", fix=None) if self.state(now) == "stale" else None
        return [result.model_copy(deep=True, update=update) for result in self._results]

    def state(self, now: datetime) -> Literal["fresh", "stale", "warming_up", "never_stored"]:
        if self._checked_at is not None:
            return "stale" if now - self._checked_at > self._freshness else "fresh"
        return "warming_up" if now - self._started_at < self._freshness else "never_stored"


check_cache = CheckCache(settings.installation_check_interval_seconds, datetime.now(UTC))
