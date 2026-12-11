"""#2073 (IH-4b-1, plan H3): readiness-warning acknowledgements, their fingerprints, and when they lapse."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import FactoryUser, InstallationAcknowledgement
from app.services.factory_audit_service import sanitize_reason
from app.services.installation.engine import CheckResult

# A warning with no check result. It never equals a fingerprint of a known or unknown result, so an acknowledgement
# made before any result lapses as soon as one arrives.
ABSENT_FINGERPRINT = "absent"
EMERGENCY_KEY_LABEL = "the emergency key"


def default_fingerprint(result: CheckResult) -> str:
    """The state and a hash of the evidence: a change in either lapses an acknowledgement."""
    digest = hashlib.sha256(json.dumps(result.evidence, sort_keys=True).encode()).hexdigest()
    return f"{result.state}:{digest}"


def current_fingerprint(result: CheckResult | None) -> str:
    """What an acknowledgement of this result holds for. An unknown state always uses the default, so it can never
    match a known state's fingerprint."""
    if result is None:
        return ABSENT_FINGERPRINT
    if result.state == "unknown":
        return default_fingerprint(result)
    from app.services.installation.checks import registered_checks

    check = next((candidate for candidate in registered_checks() if candidate.id == result.id), None)
    custom = getattr(check, "ack_fingerprint", None)
    return custom(result) if custom is not None else default_fingerprint(result)


@dataclass(frozen=True)
class Acknowledgement:
    code: str
    fingerprint: str
    reason: str
    acknowledged_at: datetime
    acknowledged_by: str


def acknowledged_by(row: InstallationAcknowledgement, user: FactoryUser | None) -> str:
    """Who acknowledged: the credential first, so the emergency key reads as such even when linked to the bootstrap
    user; then the linked user as they are now; then the label kept at the time. Never inferred from a missing user."""
    if row.actor_credential == "emergency_key":
        return EMERGENCY_KEY_LABEL
    if user is not None:
        return user.github_login or user.display_name
    return row.actor_label


async def load_acknowledgements(db: AsyncSession, scope_id: int) -> dict[str, Acknowledgement]:
    """The latest acknowledgement of each warning code for one scope."""
    rows = (await db.execute(
        select(InstallationAcknowledgement, FactoryUser)
        .outerjoin(FactoryUser, FactoryUser.id == InstallationAcknowledgement.actor_user_id)
        .where(InstallationAcknowledgement.scope_id == scope_id)
        .order_by(InstallationAcknowledgement.acknowledged_at, InstallationAcknowledgement.id)
    )).all()
    latest: dict[str, Acknowledgement] = {}
    for row, user in rows:
        latest[row.code] = Acknowledgement(
            code=row.code, fingerprint=row.fingerprint, reason=sanitize_reason(row.reason),
            acknowledged_at=row.acknowledged_at, acknowledged_by=acknowledged_by(row, user),
        )
    return latest
