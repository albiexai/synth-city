"""Read a small JSON object without repeating any of it. FastAPI's own 422 answer contains the input."""
import json
from collections.abc import Mapping
from types import UnionType
from typing import Any

from fastapi import HTTPException, Request

_NO_STORE = {"Cache-Control": "no-store"}
INVALID = "conversation_request_invalid"


async def read_quiet_json(
    request: Request, *, max_bytes: int, fields: Mapping[str, type | UnionType],
) -> dict[str, Any]:
    """The fields of the body, as in ``quiet_fields``. A body that is too long is refused with 413."""
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            raise HTTPException(413, detail=INVALID, headers=_NO_STORE)
        body.extend(chunk)
    return quiet_fields(body, fields)


def quiet_fields(body: str | bytes | bytearray, fields: Mapping[str, type | UnionType]) -> dict[str, Any]:
    """The value of each field. One that is missing is None, so its type must allow that.

    The refusal is 400 with one fixed code. A field that is not in ``fields`` is also refused.
    """
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        payload = None
    if isinstance(payload, dict) and payload.keys() <= fields.keys():
        values = {name: payload.get(name) for name in fields}
        if all(isinstance(values[name], allowed) for name, allowed in fields.items()):
            return values
    raise HTTPException(400, detail=INVALID, headers=_NO_STORE)
