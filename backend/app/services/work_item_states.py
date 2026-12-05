"""One definition of a done work item, shared by every view that counts done items (#1106)."""
from __future__ import annotations

DONE_STATUSES = ("merged", "completed")
FINISHED_STATUSES = (*DONE_STATUSES, "cancelled")


def is_done(status) -> bool:
    return status in DONE_STATUSES

# Stopped attempts remain in these lifecycle states even when the operator attention signal is suppressed.
ATTENTION_STATUSES = ("escalated", "failed")


def needs_attention(status) -> bool:
    return status in ATTENTION_STATUSES


DISPOSITION_STATUSES = {"split": ("escalated",), "waiting": ("pending", "escalated")}


def disposition_kind(status, mark: dict | None) -> str | None:
    kind = (mark or {}).get("kind")
    if status in DISPOSITION_STATUSES.get(kind, ()):
        return kind
    return None
