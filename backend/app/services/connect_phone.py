"""The Connect a phone code (#2129): where to find this factory, and nothing else.

The text holds the public URL and the instance id. Both are already public (/auth/status shows them), so the code
holds no secret and no credential of any kind.
"""
from __future__ import annotations

import io
from urllib.parse import quote

import segno
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import user_sessions
from app.services.instance_identity import read_factory_instance_id
from app.services.public_url import public_https_url

# Fixed on purpose: the level and the quiet zone must not depend on the payload. Segno raises the level by itself when the
# payload is short (boost_error), so the call below turns that off.
ERROR_LEVEL = "m"
BORDER = 4


async def connect_phone_payload(db: AsyncSession) -> str | None:
    """The text for the phone, or None unless sign-in is on, the device flow is on and the URL is HTTPS."""
    if not user_sessions.device_flow_enabled():  # true only with GitHub sign-in available and the device flow on
        return None
    url = public_https_url(user_sessions.settings.synth_city_public_url)
    if url is None:
        return None
    return f"synth-city://factory?url={quote(url, safe='')}&id={await read_factory_instance_id(db)}&v=1"


def render_svg(payload: str) -> str:
    """The code as a plain SVG: one path, no script, no link, no external reference."""
    code = segno.make(payload, error=ERROR_LEVEL, micro=False, boost_error=False)
    buffer = io.BytesIO()
    code.save(buffer, kind="svg", border=BORDER, scale=1, xmldecl=False, nl=False, omitsize=True)
    return buffer.getvalue().decode("utf-8")
