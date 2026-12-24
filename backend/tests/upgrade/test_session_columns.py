"""A v4.6 database gains the session columns of v4.7 and keeps its sessions."""

from datetime import datetime, timedelta
from hashlib import sha256

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.config import settings
from app.database import Base, _run_sqlite_compat_migrations
from app.models.base import configure_sqlite_connection
from app.services.user_sessions import resolve_session_identity

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]
V46_COLUMNS = "id, user_id, token_sha256, client, created_at, last_used_at, expires_at, revoked_at, user_agent"
V46_INSERT = text(f"INSERT INTO user_sessions ({V46_COLUMNS}) "
                  "VALUES (:id, 7, :digest, :client, :now, :now, :ends, NULL, :agent)")


@pytest.mark.parametrize("clients", ["'browser', 'device', 'mobile'", "'browser', 'device'"], ids=["v4.6", "before-mobile"])
async def test_upgrade_from_v46_keeps_sessions_and_marks_them_github(tmp_path, monkeypatch, clients):
    now = datetime(2026, 12, 20, 9)
    tokens = {1: "synthetic-browser-token", 2: "synthetic-device-token", 3: "synthetic-later-token"}
    rows = {
        key: {"id": key, "digest": sha256(token.encode()).hexdigest(), "client": "device" if key == 2 else "browser",
              "now": now, "ends": now + timedelta(days=1), "agent": f"agent {key}"}
        for key, token in tokens.items()
    }
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'v46.db'}")
    event.listen(engine.sync_engine, "connect", lambda connection, _: configure_sqlite_connection(connection))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("INSERT INTO factory_users (id, display_name, role, created_at) "
                                    "VALUES (7, 'Existing member', 'member', :now)"), {"now": now})
            await conn.execute(text("DROP TABLE user_sessions"))
            await conn.execute(text(f"""CREATE TABLE user_sessions (
                id INTEGER NOT NULL, user_id INTEGER NOT NULL, token_sha256 VARCHAR(64) NOT NULL,
                client VARCHAR NOT NULL, created_at DATETIME NOT NULL, last_used_at DATETIME NOT NULL,
                expires_at DATETIME NOT NULL, revoked_at DATETIME, user_agent VARCHAR(200), PRIMARY KEY (id),
                CONSTRAINT ck_user_sessions_client CHECK (client IN ({clients})), UNIQUE (token_sha256),
                FOREIGN KEY(user_id) REFERENCES factory_users (id) ON DELETE CASCADE
            )"""))
            await conn.execute(text("CREATE INDEX ix_user_sessions_user_id ON user_sessions (user_id)"))
            await conn.execute(V46_INSERT, [rows[1], rows[2]])
            before = (await conn.execute(text(f"SELECT {V46_COLUMNS} FROM user_sessions ORDER BY id"))).all()
        async with engine.connect() as conn:
            await _run_sqlite_compat_migrations(conn)
            await _run_sqlite_compat_migrations(conn)
            await conn.commit()
            assert (await conn.execute(text(f"SELECT {V46_COLUMNS} FROM user_sessions ORDER BY id"))).all() == before
            assert (await conn.execute(text("PRAGMA foreign_key_check"))).all() == []
        async with engine.begin() as conn:  # v4.6 code can still insert after a way back
            await conn.execute(V46_INSERT, rows[3])
            assert (await conn.execute(text("SELECT sign_in_method, remembered FROM user_sessions"))).all() == [("github", 0)] * 3
        for required in (False, True):
            monkeypatch.setattr(settings, "signin_required", required)
            async with AsyncSession(engine) as db:
                for key, token in tokens.items():
                    found = await resolve_session_identity(db, token, now, touch=False)
                    assert (found.user.id, found.session_id, found.method) == (7, key, "github")
    finally:
        await engine.dispose()
