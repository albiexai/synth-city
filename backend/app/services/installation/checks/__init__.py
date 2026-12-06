"""Registry for the checks added by installation health tasks."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.installation.engine import Check


EXPECTED_CHECK_IDS: frozenset[str] = frozenset()
_registry: dict[str, Check] = {}


def register(check: Check) -> Check:
    if check.id in _registry:
        raise ValueError(f"Duplicate installation check: {check.id}")
    _registry[check.id] = check
    return check


def registered_checks() -> tuple[Check, ...]:
    return tuple(_registry.values())
