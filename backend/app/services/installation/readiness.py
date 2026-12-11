"""Installation advisories shared by the activation route and the doctor."""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import datetime
from typing import TYPE_CHECKING

from app.services.installation import runner
from app.services.installation.engine import CheckResult

if TYPE_CHECKING:
    from app.services.installation.acknowledgements import Acknowledgement

_BLOCKERS = (
    "github.ci_on_base", "scope.ready_label", "scope.lane_labels", "scope.usable_workspace",
    "github.repo_fetchable", "users.operator_key_present", "scope.auto_merge_requirements",
)
_WARNINGS = (
    "scope.supervisor_bound", "services.backup_age", "scope.first_campaign_caution",
    "github.agent_token_rights", "resources.memory", "resources.disk",
)
_GLOBAL_CHECKS = frozenset({"users.operator_key_present", "services.backup_age", "resources.memory", "resources.disk"})
WARNING_CODES = frozenset(_WARNINGS)


def warning_result(scope_id: int, results: list[CheckResult], code: str) -> CheckResult | None:
    """The result that stands for one code in a scope's readiness, or None when there is none."""
    if code in _GLOBAL_CHECKS:
        return next((row for row in results if row.id == code and row.subject is None), None)
    row = next((row for row in results if row.id == code and row.subject == f"scope:{scope_id}"), None)
    fallback = next((row for row in results if row.id == code and row.subject is None), None)
    if row is None and fallback is not None and fallback.state == "unknown":
        return fallback
    return row


def _matched(
    scope_id: int, results: list[CheckResult], codes: tuple[str, ...], states: tuple[str, ...],
) -> Iterator[tuple[dict, CheckResult | None]]:
    for code in codes:
        row = warning_result(scope_id, results, code)
        if row is None:
            yield {"code": code, "state": "unknown", "summary": "No check result is available", "checked_at": None}, None
        elif row.state in states:
            yield {"code": code, "state": row.state, "summary": row.summary,
                   "checked_at": row.checked_at.isoformat()}, row


def _entries(
    scope_id: int, results: list[CheckResult], codes: tuple[str, ...], states: tuple[str, ...],
) -> list[dict]:
    return [entry for entry, _row in _matched(scope_id, results, codes, states)]


def would_block(scope_id: int, results: list[CheckResult]) -> list[dict]:
    return _entries(scope_id, results, _BLOCKERS, ("fail", "unknown"))


def readiness_warnings(
    scope_id: int, results: list[CheckResult], acknowledgements: Mapping[str, Acknowledgement] | None = None,
) -> list[dict]:
    """#2073 (H3): each warning says whether an acknowledgement still holds, by whom, when and why. An
    acknowledgement holds only while the check's fingerprint is unchanged; it never changes the state or summary."""
    from app.services.installation.acknowledgements import current_fingerprint

    acknowledgements = acknowledgements or {}
    warnings = []
    for entry, row in _matched(scope_id, results, _WARNINGS, ("warn", "fail", "unknown")):
        held = acknowledgements.get(entry["code"])
        if held is not None and held.fingerprint != current_fingerprint(row):
            held = None
        warnings.append({
            **entry,
            "acknowledged": held is not None,
            "acknowledged_by": held.acknowledged_by if held else None,
            "acknowledged_at": held.acknowledged_at.isoformat() if held else None,
            "reason": held.reason if held else None,
        })
    return warnings


def readiness_section(
    scope_id: int, results: list[CheckResult], cache_state: str,
    acknowledgements: Mapping[str, Acknowledgement] | None = None,
) -> dict:
    return {
        "would_block": would_block(scope_id, results),
        "warnings": readiness_warnings(scope_id, results, acknowledgements),
        "cache_state": cache_state,
    }


def cached_readiness(
    scope_id: int, *, now: datetime | None = None, acknowledgements: Mapping[str, Acknowledgement] | None = None,
) -> dict:
    state, results = runner.installation_runner.cached_checks(now)
    return readiness_section(scope_id, results, state, acknowledgements)
