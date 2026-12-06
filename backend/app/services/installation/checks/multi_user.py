"""Multi-user checks that wait for users, Directors and sign-in (steps 1 and 2)."""
from __future__ import annotations

from app.services.installation.engine import CheckContext

from . import RECOMMENDED, MachineCheck, Reading


async def _not_available(ctx: CheckContext) -> Reading:
    return Reading("unknown", "available after multi-user step 1/2")


CHECKS = tuple(
    MachineCheck(check_id, _not_available, required_modes=RECOMMENDED)
    for check_id in ("users.first_admin", "users.every_team_has_director", "signin.configured", "signin.allowlist")
)
