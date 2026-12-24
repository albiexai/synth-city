"""A database with two linked chats of one Supervisor.

It is a real SQLite file. Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database
(postgresql+asyncpg://...) to run the same tests on PostgreSQL. Hosted CI has no PostgreSQL server.
"""
import os
from datetime import datetime
from uuid import uuid4

import pytest_asyncio
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.base import configure_sqlite_connection
from app.models.database import ConversationLink, FactoryUser, MailExternalActor

NOW = datetime(2026, 12, 24, 12)
ACTOR = 7


def link(number: int, **columns) -> ConversationLink:
    return ConversationLink(**{
        "id": number, "channel": "slack", "account_key": "T1:A1", "chat_key": f"D{number}", "sender_key": "U1",
        "actor_id": ACTOR, "owner_user_id": 1, "conversation_id": uuid4(), "receives_unprompted": False,
        "created_at": NOW, "linked_at": NOW, **columns,
    })


@pytest_asyncio.fixture
async def sessions(tmp_path):
    url, options, schema = os.environ.get("SYNTH_CITY_TEST_POSTGRES_URL", ""), {}, f"chat_{uuid4().hex}"
    if url:
        options = {"connect_args": {"server_settings": {"search_path": schema}}}
    engine = create_async_engine(url or f"sqlite+aiosqlite:///{tmp_path}/chat.db", hide_parameters=True, **options)
    if not url:
        event.listen(engine.sync_engine, "connect", lambda connection, _: configure_sqlite_connection(connection))
    try:
        async with engine.begin() as conn:
            if url:
                await conn.execute(text(f"CREATE SCHEMA {schema}"))
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        async with maker.begin() as db:
            db.add_all([FactoryUser(id=1, display_name="Owner", role="admin"),
                        MailExternalActor(id=ACTOR, actor_key="chat", display_name="Supervisor", token_hash="x")])
            await db.flush()
            db.add_all([link(1), link(2)])
        yield maker
    finally:
        if url:
            async with engine.begin() as conn:
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await engine.dispose()
