"""Installation advisories shared by the activation route and the doctor."""
from __future__ import annotations

from datetime import UTC, datetime

from app.services.installation import engine
from app.services.installation.engine import CheckResult

_BLOCKERS = (
    "github.ci_on_base", "scope.ready_label", "scope.lane_labels", "scope.usable_workspace",
    "github.repo_fetchable", "users.operator_key_present", "scope.auto_merge_requirements",
)
_WARNINGS = (
    "scope.supervisor_bound", "services.backup_age", "scope.first_campaign_caution",
    "github.agent_token_rights", "resources.memory", "resources.disk",
)
_GLOBAL_CHECKS = frozenset({"users.operator_key_present", "services.backup_age", "resources.memory", "resources.disk"})


def _entries(
    scope_id: int, results: list[CheckResult], codes: tuple[str, ...], states: tuple[str, ...],
) -> list[dict]:
    subject = f"scope:{scope_id}"
    scoped = {row.id: row for row in results if row.subject == subject}
    unscoped = {row.id: row for row in results if row.subject is None}
    entries = []
    for code in codes:
        if code in _GLOBAL_CHECKS:
            row = unscoped.get(code)
        else:
            row = scoped.get(code)
            fallback = unscoped.get(code)
            if row is None and fallback is not None and fallback.state == "unknown":
                row = fallback
        if row is None:
            entries.append({"code": code, "state": "unknown", "summary": "No check result is available",
                            "checked_at": None})
        elif row.state in states:
            entries.append({"code": code, "state": row.state, "summary": row.summary,
                            "checked_at": row.checked_at.isoformat()})
    return entries


def would_block(scope_id: int, results: list[CheckResult]) -> list[dict]:
    return _entries(scope_id, results, _BLOCKERS, ("fail", "unknown"))


def readiness_warnings(scope_id: int, results: list[CheckResult], acknowledged: set[str]) -> list[dict]:
    return [
        {**entry, "acknowledged": entry["code"] in acknowledged}
        for entry in _entries(scope_id, results, _WARNINGS, ("warn", "fail", "unknown"))
    ]


def readiness_section(scope_id: int, results: list[CheckResult], cache_state: str) -> dict:
    return {
        "would_block": would_block(scope_id, results),
        "warnings": readiness_warnings(scope_id, results, set()),
        "cache_state": cache_state,
    }


def cached_readiness(scope_id: int, *, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    cache = engine.check_cache
    return readiness_section(scope_id, cache.results(now), cache.state(now))
