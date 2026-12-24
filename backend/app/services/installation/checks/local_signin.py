"""Does the factory's public address accept local sign-in? (v4.7 SI-A15)

A proxy on the factory's own computer that does not forward the original address makes every visitor look local. Only
the factory can see that: it asks its own public address what it tells a visitor. One ordinary request can show such a
proxy, but it cannot show that a proxy forwards the address, because the public name alone already makes the request
foreign. So this check never passes.
"""
from __future__ import annotations

import asyncio
import json

import httpx

from app.services.installation.engine import NOT_MEASURABLE, CheckContext, Fix
from app.services.instance_identity import read_factory_instance_id
from app.services.public_url import public_https_url

from . import DATABASE_UNAVAILABLE, RECOMMENDED, MachineCheck, Reading, read_database

TIME_LIMIT_SECONDS = 5
_ANSWER_LIMIT_BYTES = 64 * 1024
_HEADERS = {"Accept": "application/json", "Accept-Encoding": "identity"}
_PROXY_ADVICE = Fix(kind="info", text="Make the proxy send X-Forwarded-For and keep the public Host header.")


async def _read_status(url: str) -> dict | None:
    """The address's own answer, or None. The answer can come from anybody, so its size and time are limited."""
    body = bytearray()
    try:
        # trust_env=False: no proxy, and so no proxy password, from the controller's environment.
        async with (
            asyncio.timeout(TIME_LIMIT_SECONDS),
            httpx.AsyncClient(headers=_HEADERS, timeout=TIME_LIMIT_SECONDS, follow_redirects=False,
                              trust_env=False) as client,
            client.stream("GET", url) as response,
        ):
            if response.status_code != 200:
                return None
            async for chunk in response.aiter_raw():
                body += chunk
                if len(body) > _ANSWER_LIMIT_BYTES:
                    return None
        answer = json.loads(body)
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError):
        return None
    return answer if isinstance(answer, dict) else None


async def _local_not_public(ctx: CheckContext) -> Reading | list[Reading]:
    address = public_https_url(ctx.settings.synth_city_public_url)
    if not ctx.settings.signin_required or address is None:
        return []
    instance_id = await read_database(ctx, read_factory_instance_id)
    if instance_id is None:
        return Reading("unknown", DATABASE_UNAVAILABLE)

    answer = await _read_status(f"{address}{ctx.settings.api_v1_prefix}/auth/status")
    if answer is None:
        return Reading("unknown", "The public address gave no usable answer")
    if answer.get("instance_id") != str(instance_id):
        return Reading("unknown", "The public address belongs to another factory")
    local = answer.get("local_signin_available")
    if local is True:
        return Reading(
            "warn", "The public address accepts local sign-in. Make the proxy forward the original address.",
            fix=_PROXY_ADVICE,
        )
    if local is False:
        return Reading("unknown", "This check cannot see whether the proxy forwards the original address",
                       {"observation": NOT_MEASURABLE}, fix=_PROXY_ADVICE)
    return Reading("unknown", "The public address does not say whether it accepts local sign-in")


CHECKS = (MachineCheck("signin.local_not_public", _local_not_public, required_modes=RECOMMENDED),)
