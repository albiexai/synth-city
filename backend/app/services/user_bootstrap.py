"""Initialize the factory's operator identity and its legacy team access."""

from datetime import datetime

from sqlalchemy import insert, literal, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.config import settings
from app.models.database import FACTORY_BOOTSTRAP_INDEX, AgentTeamPreset, FactoryUser, TeamDirector
from app.services.user_sessions import required_signin

_BOOTSTRAP_ID = select(FactoryUser.id).where(FactoryUser.is_bootstrap.is_(True))


async def ensure_bootstrap_admin(conn: AsyncConnection) -> tuple[int, bool]:
    """Insert the singleton and backfill existing teams on the caller's transaction."""
    dialect = conn.dialect.name
    new_user = postgresql_insert if dialect == "postgresql" else sqlite_insert
    predicate = FACTORY_BOOTSTRAP_INDEX.dialect_options[dialect]["where"]
    now = datetime.utcnow()
    user_id = await conn.scalar(
        new_user(FactoryUser)
        .values(display_name="Director", role="admin", is_bootstrap=True, created_at=now)
        .on_conflict_do_nothing(index_elements=[FactoryUser.is_bootstrap], index_where=predicate)
        .returning(FactoryUser.id)
    )
    if user_id is None:
        return (await conn.execute(_BOOTSTRAP_ID)).scalar_one(), False

    await conn.execute(insert(TeamDirector).from_select(
        ("preset_id", "user_id", "added_at"),
        select(AgentTeamPreset.id, literal(user_id), literal(now)),
    ))
    return user_id, True


async def bootstrap_user_id(db: AsyncSession) -> int:
    """Resolve the bootstrap row, creating it for metadata-only fixtures when enabled."""
    user_id = await db.scalar(_BOOTSTRAP_ID)
    if user_id is not None:
        return user_id
    if not settings.operator_token and not required_signin():
        raise RuntimeError("Cannot initialize the bootstrap user without a configured operator key")
    user_id, _created = await ensure_bootstrap_admin(await db.connection())
    return user_id
