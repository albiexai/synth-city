"""Admission for the selected factory read projections."""
import asyncio
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from math import ceil
from time import monotonic
from weakref import WeakKeyDictionary

from fastapi import HTTPException

from app.config import settings
from app.services.operations_health_service import TEAM_SUMMARY_OVERLOAD, operations_health_service

_MAX_CLIENTS = 2048
_OVERLOAD_REFRESH_SECONDS = 2
_OVERLOAD_READ_TIMEOUT = 0.25


@dataclass(frozen=True)
class ReadLimits:
    max_concurrent: int
    requests_per_second: float
    burst: int
    retry_after_seconds: int
    overloaded: bool


def effective_read_limits(overloaded: bool) -> ReadLimits:
    factor = settings.factory_read_overload_factor if overloaded else 1.0
    return ReadLimits(
        max_concurrent=settings.factory_read_concurrency,
        requests_per_second=settings.factory_read_requests_per_second * factor,
        burst=max(1, int(settings.factory_read_burst * factor)),
        retry_after_seconds=ceil(1 / factor),
        overloaded=overloaded,
    )


def _client_key(visibility: tuple, remote_address: str) -> tuple:
    if visibility[0] == "operator":
        return ("operator",)
    if visibility[0] in {"actor", "member", "user"}:
        return (visibility[0], visibility[1])
    return ("address", remote_address)


def _refuse(reason: str, delay: int) -> None:
    raise HTTPException(429, reason, headers={"Retry-After": str(delay)})


class HeavyReadAdmission:
    def __init__(self) -> None:
        self._running = 0
        self._overloaded = False
        self._refresh_after = float("-inf")
        # A server has one engine. Weak keys keep isolated databases from
        # sharing budgets or extending an engine's lifetime.
        self._clients: WeakKeyDictionary = WeakKeyDictionary()

    def health_limits(self, reasons: list[str]) -> ReadLimits:
        if "findings_unreadable" not in reasons:
            self._overloaded = TEAM_SUMMARY_OVERLOAD in reasons
            self._refresh_after = monotonic() + _OVERLOAD_REFRESH_SECONDS
        return effective_read_limits(self._overloaded)

    async def admit(self, database, visibility: tuple, remote_address: str) -> ReadLimits:
        now = monotonic()
        if now >= self._refresh_after:
            refresh_after = now + _OVERLOAD_REFRESH_SECONDS
            self._refresh_after = refresh_after
            try:
                async with asyncio.timeout(_OVERLOAD_READ_TIMEOUT):
                    observed = await operations_health_service.team_summary_overloaded()
            except TimeoutError:
                observed = None
            if observed is not None and self._refresh_after == refresh_after:
                self._overloaded = observed
        limits = effective_read_limits(self._overloaded)
        now = monotonic()
        clients = self._clients.setdefault(database, OrderedDict())
        key = _client_key(visibility, remote_address)
        previous = clients.get(key)
        if previous is None:
            if len(clients) >= _MAX_CLIENTS:
                oldest = next(iter(clients.values()))
                full_after = settings.factory_read_burst / (
                    settings.factory_read_requests_per_second * settings.factory_read_overload_factor
                )
                idle_for = now - oldest[1]
                if idle_for < full_after:
                    _refuse("read_budget_exceeded", max(limits.retry_after_seconds, ceil(full_after - idle_for)))
                clients.popitem(last=False)
            tokens = limits.burst
        else:
            tokens = min(limits.burst, previous[0] + (now - previous[1]) * limits.requests_per_second)
        if tokens < 1:
            _refuse("read_budget_exceeded", max(
                limits.retry_after_seconds, ceil((1 - tokens) / limits.requests_per_second),
            ))
        clients[key] = (tokens - 1, now)
        clients.move_to_end(key)
        return limits

    @contextmanager
    def producer(self, limits: ReadLimits):
        if self._running >= limits.max_concurrent:
            _refuse("read_pool_busy", limits.retry_after_seconds)
        self._running += 1
        try:
            yield
        finally:
            self._running -= 1


heavy_read_admission = HeavyReadAdmission()
