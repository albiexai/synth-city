"""Installation fixes that the controller can perform with existing operations."""
import re
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import TeamGithubScope

_DESCRIPTIONS = {
    "refresh_checks": "Refresh the installation checks and update their cached results.",
    "rerun_activation_readiness": "Re-evaluate activation readiness for the selected repository scope.",
}
_SCOPE_ID = re.compile(r"[1-9][0-9]{0,18}")


@dataclass(frozen=True)
class FixAction:
    name: str
    description: str
    scope_id: int | None = None


async def resolve_action(db: AsyncSession, action_id: str) -> FixAction:
    if action_id == "refresh_checks":
        return FixAction(action_id, _DESCRIPTIONS[action_id])

    name, _, target = action_id.partition(":")
    if name != "rerun_activation_readiness" or not _SCOPE_ID.fullmatch(target):
        raise HTTPException(404, detail="installation_fix_not_found")
    scope_id = int(target)
    if scope_id >= 2**63 or await db.get(TeamGithubScope, scope_id) is None:
        raise HTTPException(404, detail="GitHub scope not found")
    return FixAction(name, _DESCRIPTIONS[name], scope_id)
