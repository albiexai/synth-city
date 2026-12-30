"""Short, process-local sharing for the selected factory read representations."""

import asyncio
import hashlib
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass
from time import monotonic
from typing import Any

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from app.services.heavy_read_admission import heavy_read_admission


READ_TTL_SECONDS = 5
_ENTRY_LIMIT = 128
_ENTITY_TAG = re.compile(r'\s*(?:W/)?("[\x21\x23-\x7e\x80-\xff]*")\s*(?:,|$)')
_VARY = "X-Synth-City-Operator-Token, X-Synth-City-Session-Token"


@dataclass(frozen=True, slots=True)
class _Representation:
    body: bytes
    etag: str
    expires_at: float


@dataclass(frozen=True, slots=True)
class _Value:
    value: Any
    expires_at: float


def _not_modified(condition: str, etag: str) -> bool:
    condition = condition.strip()
    if condition == "*":
        return True
    position = 0
    matched = False
    while position < len(condition):
        if condition[position] in ", \t":  # Empty members of an HTTP list are ignored.
            position += 1
            continue
        tag = _ENTITY_TAG.match(condition, position)
        if tag is None:
            return False
        matched |= tag[1] == etag  # If-None-Match uses weak comparison for GET.
        position = tag.end()
    return matched


class SharedReadCache:
    def __init__(self) -> None:
        self._entries: OrderedDict[Hashable, _Representation | _Value] = OrderedDict()
        self._flights: dict[Hashable, asyncio.Future[_Representation | _Value | None]] = {}

    async def _read(
        self, key: Hashable, load: Callable[[], Awaitable[Any]], entry_of: Callable[[Any, float], Any],
        retain: Callable[[Any], bool] | None,
    ) -> Any:
        while True:
            entry = self._entries.get(key)
            if entry is not None:
                if entry.expires_at > monotonic():
                    self._entries.move_to_end(key)
                    return entry
                del self._entries[key]

            pending = self._flights.get(key)
            if pending is None:
                pending = asyncio.get_running_loop().create_future()
                self._flights[key] = pending
                break
            entry = await asyncio.shield(pending)
            if entry is not None:
                return entry

        # The producer runs inside its request. Its session stays live until it finishes or cancels.
        expires_at = monotonic() + READ_TTL_SECONDS
        try:
            value = await load()
            entry = entry_of(value, expires_at)
            if expires_at > monotonic() and (retain is None or retain(value)):
                self._entries[key] = entry
                if len(self._entries) > _ENTRY_LIMIT:
                    self._entries.popitem(last=False)
            pending.set_result(entry)
            return entry
        except asyncio.CancelledError:
            # A waiting request can take over with its own session.
            pending.set_result(None)
            raise
        except BaseException as error:
            pending.set_exception(error)
            pending.exception()  # The producer may be the only request.
            raise
        finally:
            del self._flights[key]

    async def _admitted(self, database, visibility, remote_address, load):
        limits = await heavy_read_admission.admit(database, visibility, remote_address)

        async def admitted_load():
            with heavy_read_admission.producer(limits):
                return await load()

        return admitted_load

    async def value(
        self, *, database: Hashable, visibility: Hashable, query: Hashable,
        load: Callable[[], Awaitable[Any]], remote_address: str,
    ) -> Any:
        """One loaded value that all readers share, with the lifetime, single flight and admission of ``response``.

        ``visibility`` counts only for admission. The value is not projected for any reader, so it must not leave the
        caller as it is: not in a response, an ETag or a log.
        """
        load = await self._admitted(database, visibility, remote_address, load)
        # "value" cannot be the visibility of a ``response``, which is a tuple.
        return (await self._read((database, "value", query), load, _Value, None)).value

    async def response(
        self, *, database: Hashable, visibility: Hashable, query: Hashable, condition: str,
        load: Callable[[], Awaitable[Any]], model: type[BaseModel] | None = None,
        retain: Callable[[Any], bool] | None = None, cache_control: str = "private, no-cache",
        remote_address: str | None = None,
    ) -> Response:
        def representation(value, expires_at):
            body = (model.model_validate(value).model_dump_json(by_alias=True).encode() if model else
                    JSONResponse(jsonable_encoder(value)).body)
            return _Representation(body, f'"{hashlib.sha256(body).hexdigest()}"', expires_at)

        if remote_address is not None:
            load = await self._admitted(database, visibility, remote_address, load)
        entry = await self._read((database, visibility, query), load, representation, retain)
        headers = {"ETag": entry.etag, "Cache-Control": cache_control, "Vary": _VARY}
        if _not_modified(condition, entry.etag):
            return Response(status_code=304, headers=headers)
        return Response(entry.body, media_type="application/json", headers=headers)


shared_read_cache = SharedReadCache()
