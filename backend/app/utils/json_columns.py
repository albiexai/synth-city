"""Compare a whole JSON column with a value, on SQLite and on PostgreSQL.

PostgreSQL has no equality for its type ``json``: a plain ``==`` stops there with "operator does not exist". Its
``jsonb`` has one, so both sides are cast to it there. SQLite compares the stored text, as before.
``jsonb`` refuses a text with an escaped NUL (``\\u0000``): that statement stops with an error and writes nothing.
"""
from typing import Any

from sqlalchemy import JSON, ColumnElement, literal, or_
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement


class _Stored(FunctionElement):
    type = JSON()
    inherit_cache = True


@compiles(_Stored)
def _stored(element, compiler, **kw):
    return compiler.process(element.clauses, **kw)


@compiles(_Stored, "postgresql")
def _stored_postgresql(element, compiler, **kw):
    return f"CAST({compiler.process(element.clauses, **kw)} AS JSONB)"


def same_json(column, value: Any) -> ColumnElement[bool]:
    """The JSON column still holds ``value``. ``None`` is empty: SQL null or a JSON null."""
    same = _Stored(column) == _Stored(literal(JSON.NULL if value is None else value, JSON()))
    return or_(column.is_(None), same) if value is None else same


def same_value(column, value: Any) -> ColumnElement[bool]:
    """``column == value`` for a column of any type. As there, ``None`` is only SQL null."""
    return same_json(column, value) if value is not None and isinstance(column.type, JSON) else column == value
