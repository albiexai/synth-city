"""#3211: an index with a condition has it on SQLite and on PostgreSQL.

PostgreSQL ignores ``sqlite_where``. Without its own condition the index covers all rows, so an issue could get only one
plan approval in its life. The cases with a server are opt-in: set SYNTH_CITY_TEST_POSTGRES_URL to an isolated,
disposable database (postgresql+asyncpg://...). Hosted CI has no PostgreSQL server; the PR records the local run.
"""
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import event, select, text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateIndex

from app import database
from app.config import settings
from app.models.database import (
    AgentTeamPreset, Base, GithubApprovalRequest, GithubWorkItem, MailTeamMember, TeamGithubScope,
)

pytestmark = pytest.mark.invariant

URL = os.environ.get("SYNTH_CITY_TEST_POSTGRES_URL", "")
needs_postgres = pytest.mark.skipif(not URL, reason="Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated database")
NAME = "uix_github_approval_requests_pending_work_item"
DEFINITION = text(f"SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() AND indexname = '{NAME}'")


def test_every_index_condition_is_there_for_both_databases():
    def condition(index, dialect):
        return str(CreateIndex(index).compile(dialect=dialect.dialect())).partition(" WHERE ")[2]

    conditions = {index.name: (condition(index, sqlite), condition(index, postgresql))
                  for table in Base.metadata.tables.values() for index in table.indexes}
    assert conditions[NAME][0] == "status = 'pending'"
    # Only the way to write a boolean differs.
    assert {name: pair for name, pair in conditions.items()
            if pair[0].replace(" IS 1", " IS true") != pair[1]} == {}


@pytest_asyncio.fixture
async def engine():
    pytest.importorskip("asyncpg")
    schema = f"indexes_{uuid4().hex}"
    scoped = create_async_engine(URL, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with scoped.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
            await conn.run_sync(Base.metadata.create_all)
        yield scoped
    finally:
        async with scoped.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await scoped.dispose()


async def _item(engine):
    """A work item, and a function that stores one approval request for it."""
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker.begin() as db:
        team = AgentTeamPreset(name="Team")
        db.add(team)
        await db.flush()
        scope = TeamGithubScope(preset_id=team.id, repo_owner="Acme", repo_name="App", repo_path="/fixture",
                                base_ref="origin/main")
        member = MailTeamMember(identity_key="builder", repo_id="app", repo_path="/fixture", repo_name="App",
                                display_name="Builder")
        db.add_all([scope, member])
        await db.flush()
        item = GithubWorkItem(scope_id=scope.id, issue_number=1, issue_title="Fixture", issue_type="code",
                              issue_url="https://example.invalid/i", github_updated_at=team.created_at)
        db.add(item)
        await db.flush()

    async def request(number, status):
        async with maker.begin() as db:
            db.add(GithubApprovalRequest(
                work_item_id=item.id, request_kind="initial_plan", dispatch_nonce="nonce", approval_round=number,
                owner_member_id=member.id, leader_member_id=member.id, request_fingerprint=str(number), status=status))

    async def stored():
        async with maker() as db:
            return (await db.scalars(
                select(GithubApprovalRequest.status).order_by(GithubApprovalRequest.approval_round))).all()

    return request, stored


@needs_postgres
@pytest.mark.asyncio
async def test_decided_request_leaves_room_for_one_pending_request(engine):
    request, stored = await _item(engine)
    await request(1, "approved")
    await request(2, "pending")
    with pytest.raises(IntegrityError, match=NAME):
        await request(3, "pending")
    assert await stored() == ["approved", "pending"]


@needs_postgres
@pytest.mark.asyncio
async def test_start_replaces_an_old_approval_index_once(engine, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(settings, "database_url", URL)
    monkeypatch.setattr(database, "engine", engine)
    async with engine.begin() as conn:
        await conn.execute(text(f"DROP INDEX {NAME}"))
        await conn.execute(text(f"CREATE UNIQUE INDEX {NAME} ON github_approval_requests (work_item_id)"))
    request, stored = await _item(engine)
    await request(1, "approved")
    with pytest.raises(IntegrityError, match=NAME):
        await request(2, "pending")

    changes = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record(_connection, _cursor, statement, *_):
        if NAME in statement and statement.startswith(("DROP", "CREATE")):
            changes.append(statement.split()[0])

    for _start in range(2):
        await database.init_db()
        assert changes == ["DROP", "CREATE"]
        async with engine.connect() as conn:
            assert (await conn.scalar(DEFINITION)).endswith("WHERE ((status)::text = 'pending'::text)")
    await request(2, "pending")
    with pytest.raises(IntegrityError, match=NAME):
        await request(3, "pending")
    assert await stored() == ["approved", "pending"]
