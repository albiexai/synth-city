"""#3202: a guard that compares a whole JSON column works on SQLite and on PostgreSQL."""
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import JSON, Column, Integer, MetaData, String, Table, insert, null, select, text, update
from sqlalchemy.dialects import sqlite
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.utils.json_columns import same_json, same_value

metadata = MetaData()
rows = Table("json_rows", metadata, Column("id", Integer, primary_key=True), Column("name", String), Column("held", JSON))


@pytest_asyncio.fixture(params=["sqlite", "postgresql"])
async def conn(request):
    url, schema = "sqlite+aiosqlite:///:memory:", None
    if request.param == "postgresql":
        url, schema = os.environ.get("SYNTH_CITY_TEST_POSTGRES_URL", ""), f"t3202_{uuid.uuid4().hex}"
        if not url:
            pytest.skip("Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated PostgreSQL database")
    engine = create_async_engine(
        url, **({"connect_args": {"server_settings": {"search_path": schema}}} if schema else {}))
    try:
        async with engine.connect() as connection:
            if schema:
                await connection.execute(text(f"CREATE SCHEMA {schema}"))
            await connection.run_sync(metadata.create_all)
            yield connection
            await connection.rollback()  # the schema was never committed
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("stored, asked, same, plain", [
    ({"a": 1, "b": ["x"]}, {"a": 1, "b": ["x"]}, True, True),
    ({"a": 1}, {"a": 2}, False, False),
    (["x"], ["x", "y"], False, False),
    ({}, {}, True, True),
    ({"a": "é"}, {"a": "é"}, True, True),
    (null(), None, True, True),
    (JSON.NULL, None, True, False),
    ({}, None, False, False),
    (null(), {}, False, False),
    (JSON.NULL, {}, False, False),
])
async def test_a_guard_writes_only_while_the_json_column_holds_the_value(conn, stored, asked, same, plain):
    """``same_json`` takes both empty forms for ``None``; ``same_value`` keeps the meaning of ``==``."""
    await conn.execute(insert(rows).values(id=1, name="before", held=stored))
    for condition, expected in ((same_json(rows.c.held, asked), same), (same_value(rows.c.held, asked), plain)):
        written = await conn.execute(update(rows).where(rows.c.id == 1, condition).values(name="after"))
        assert written.rowcount == int(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("stored, asked", [("a\u0000", "a\u0000"), ("a\u0000", "b"), ("a", "a\u0000")])
async def test_an_escaped_nul_never_passes_a_guard_wrongly(conn, stored, asked):
    """PostgreSQL's ``jsonb`` refuses this text, so the guarded write stops with an error and changes nothing."""
    await conn.execute(insert(rows).values(id=1, name="before", held={"a": stored}))
    write = update(rows).where(rows.c.id == 1, same_value(rows.c.held, {"a": asked})).values(name="after")
    if conn.dialect.name == "sqlite":
        assert (await conn.execute(write)).rowcount == int(stored == asked)
        return
    with pytest.raises(DBAPIError, match="u0000"):
        async with conn.begin_nested():
            await conn.execute(write)
    assert await conn.scalar(select(rows.c.name)) == "before"


@pytest.mark.asyncio
async def test_a_plain_column_compares_as_before(conn):
    await conn.execute(insert(rows), [{"id": 1, "name": "a"}, {"id": 2, "name": None}])
    for value, found in (("a", [1]), (None, [2]), ("b", [])):
        assert list(await conn.scalars(select(rows.c.id).where(same_value(rows.c.name, value)))) == found


def test_sqlite_gets_the_same_statement_as_before():
    new, old = (str(select(rows.c.id).where(condition).compile(dialect=sqlite.dialect()))
                for condition in (same_json(rows.c.held, {"a": 1}), rows.c.held == {"a": 1}))
    assert new.replace("param_1", "held_1") == old
