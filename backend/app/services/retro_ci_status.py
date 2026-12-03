"""Read-side timing from the append-only GitHub commit status history."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby

from sqlalchemy.engine import Row

STATUS_SOURCE = "github_commit_status_history"
RequiredRunKey = tuple[str, int] | tuple[str, int, int, str, int]


@dataclass(frozen=True)
class StatusRun:
    repository: str
    scope_id: int
    pr_number: int
    head_sha: str
    check_name: str
    status_id: int
    required: bool | None
    started_at: datetime | None
    completed_at: datetime | None
    conclusion: str
    observed_at: datetime

    @property
    def key(self) -> RequiredRunKey:
        return self.repository, self.scope_id, self.pr_number, self.head_sha, self.status_id


def status_actor(repository: str, context: str) -> str:
    return f"{repository}[commit status]:{context}"


def _status_run(pending: list[Row], final: list[Row]) -> StatusRun:
    last = final[-1] if final else pending[-1]
    started = pending[0].created_at if pending else None
    completed = (last.updated_at or last.created_at) if final else None
    if completed is not None and last.created_at is not None and completed < last.created_at:
        completed = None
    return StatusRun(
        repository=last.repository.lower(), scope_id=last.scope_id, pr_number=last.pr_number,
        head_sha=last.head_sha, check_name=last.context, status_id=last.status_id,
        required={"required": True, "not_required": False, "unknown": None}[last.required_state],
        started_at=started, completed_at=completed,
        conclusion="failure" if last.state == "error" else last.state, observed_at=last.observed_at,
    )


def status_runs(rows: Iterable[Row], as_of: datetime) -> list[StatusRun]:
    """One run per pending/final cycle, within the same exact PR head and context."""
    contexts: dict[tuple[str, int, int, str, str], dict[int, Row]] = defaultdict(dict)
    for row in rows:
        recorded_at = row.created_at or row.updated_at or row.observed_at
        if max(row.observed_at, recorded_at, row.updated_at or recorded_at) > as_of:
            continue
        events = contexts[row.repository.lower(), row.scope_id, row.pr_number, row.head_sha, row.context]
        # Prefer explicit requirement evidence for this REST event. A later failed lookup cannot erase it.
        previous = events.get(row.status_id)
        if previous is None or (row.required_state != "unknown", row.observed_at) > (
            previous.required_state != "unknown", previous.observed_at
        ):
            events[row.status_id] = row

    runs = []
    for events in contexts.values():
        ordered = sorted(events.values(), key=lambda row: (
            row.created_at or row.updated_at or row.observed_at, row.status_id,
        ))
        pending = []
        for is_pending, group in groupby(ordered, key=lambda row: row.state == "pending"):
            if is_pending:
                pending = list(group)
            else:
                runs.append(_status_run(pending, list(group)))
                pending = []
        if pending:
            runs.append(_status_run(pending, []))
    return runs
