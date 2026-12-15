"""#2129: the Connect a phone QR code. The payload holds the public URL and the instance id, never a secret."""
import re
from urllib.parse import quote
from xml.etree import ElementTree

import pytest
import pytest_asyncio
import segno
from httpx import ASGITransport, AsyncClient

from app import database
from app.api.v1.read_authority import READ_AUTHORITY
from app.config import settings
from app.main import app
from app.services import connect_phone
from tests.users.test_user_sessions import issue_session, signin_config as signin_config  # noqa: F401
from tests.users.test_users_api import OPERATOR, refusal, user_store as user_store  # noqa: F401

PATH = f"{settings.api_v1_prefix}/installation/connect-phone"
STATUS = f"{settings.api_v1_prefix}/auth/status"
PUBLIC_URL = "https://factory.invalid"
BORDER = 4  # the quiet zone of the specification, written out here so a change to the constant is seen


@pytest_asyncio.fixture
async def client(user_store, signin_config, monkeypatch):  # noqa: F811
    monkeypatch.setattr(database, "AsyncSessionLocal", user_store)
    signin_config.github_device_flow_enabled = True
    signin_config.mobile_session_idle_minutes = 60
    signin_config.mobile_session_max_hours = 24
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


def payload_for(url, instance_id):
    return f"synth-city://factory?url={quote(url, safe='')}&id={instance_id}&v=1"


def matrix_of(svg):
    """The dark modules of a Segno SVG: one path of horizontal runs, with the quiet zone removed."""
    root = ElementTree.fromstring(svg)
    path, = root.iter("{http://www.w3.org/2000/svg}path")
    size = int(root.get("viewBox").split()[2])
    x = y = 0.0
    dark = set()
    for command, first, second in re.findall(r"([Mhm])(-?[\d.]+)(?: (-?[\d.]+))?", path.get("d")):
        if command == "M":
            x, y = float(first), float(second)
        elif command == "m":
            x, y = x + float(first), y + float(second)
        else:
            dark.update((int(y), int(x) + step) for step in range(int(first)))
            x += float(first)
    border = BORDER
    return tuple(
        tuple(int((row + border, col + border) in dark) for col in range(size - 2 * border))
        for row in range(size - 2 * border)
    )


def expected_matrix(payload):
    return tuple(tuple(row) for row in segno.make(payload, error="m", micro=False, boost_error=False).matrix)


# Every real payload is longer than 86 bytes, so Segno never has room to raise the level. A short one has.
SHORT_PAYLOAD = "synth-city://factory"


async def instance_id(client):
    return (await client.get(STATUS)).json()["instance_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [PUBLIC_URL, "https://factory.example.ts.net:8443/base/"])
async def test_payload_matches_the_settings(url, client, user_store, signin_config):  # noqa: F811
    signin_config.synth_city_public_url = url
    _, _, admin = await issue_session(user_store, "fixture-admin", role="admin")

    response = await client.get(PATH, headers=admin)

    expected = payload_for(url.rstrip("/"), await instance_id(client))
    assert response.status_code == 200
    assert response.json()["available"] is True
    assert response.json()["payload"] == expected
    assert response.headers["cache-control"] == "no-store"
    assert matrix_of(response.json()["svg"]) == expected_matrix(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"github_device_flow_enabled": False},
        {"github_oauth_client_id": ""},
        {"synth_city_public_url": ""},
        {"synth_city_public_url": "http://factory.invalid"},
        {"synth_city_public_url": "https://"},
        {"synth_city_public_url": "https:///path"},
        {"synth_city_public_url": "https://user:synthetic@factory.invalid"},
        {"synth_city_public_url": "https://factory.invalid/?a=b"},
        {"synth_city_public_url": "https://factory.invalid/#fragment"},
        {"synth_city_public_url": "https://factory.invalid/a b"},
        {"synth_city_public_url": "https://factory.invalid:notaport"},
    ],
    ids=lambda change: "-".join(f"{key}={value or 'empty'}" for key, value in change.items()),
)
async def test_nothing_is_shown_when_a_condition_fails(change, client, signin_config):  # noqa: F811
    for name, value in change.items():
        setattr(signin_config, name, value)

    response = await client.get(PATH, headers=OPERATOR)

    assert response.status_code == 200
    assert response.json() == {"available": False}


@pytest.mark.asyncio
async def test_a_page_read_without_the_key_is_answered_not_refused(client, signin_config):  # noqa: F811
    # The browser sends the Director key only on some reads, and not on this one. With sign-in off and a key configured,
    # the read must still get a plain answer (#2129, V2 review 1191, V1 review 1192).
    signin_config.github_oauth_client_id = ""
    assert signin_config.operator_token

    response = await client.get(PATH)

    assert response.status_code == 200
    assert response.json() == {"available": False}


@pytest.mark.asyncio
async def test_only_admins_read_the_code(client, user_store, signin_config):  # noqa: F811
    _, _, member = await issue_session(user_store, "fixture-member")
    _, _, phone = await issue_session(user_store, "fixture-phone", client="mobile")
    _, _, admin = await issue_session(user_store, "fixture-admin", role="admin")

    assert READ_AUTHORITY[("GET", PATH)] == "admin"
    assert refusal(await client.get(PATH)) == (401, "signin_required")
    assert refusal(await client.get(PATH, headers=member)) == (403, "admin_required")
    assert refusal(await client.get(PATH, headers=phone)) == (403, "admin_required")
    assert (await client.get(PATH, headers=admin)).json()["available"] is True
    assert (await client.get(PATH, headers=OPERATOR)).json()["available"] is True


@pytest.mark.asyncio
async def test_the_answer_holds_no_secret(client, user_store, signin_config):  # noqa: F811
    _, _, admin = await issue_session(user_store, "fixture-admin", role="admin")

    answer = (await client.get(PATH, headers=admin)).json()

    assert set(answer) == {"available", "payload", "svg"}
    for secret in (signin_config.github_oauth_client_secret, signin_config.operator_token, *admin.values()):
        assert secret not in answer["payload"] + answer["svg"]


def test_the_svg_is_a_plain_drawing_of_the_payload():
    payload = payload_for(PUBLIC_URL, "7d444840-9dc0-4f2e-8d6a-1b3f5c9e0a11")

    svg = connect_phone.render_svg(payload)

    root = ElementTree.fromstring(svg)
    assert [element.tag.rpartition("}")[2] for element in root.iter()] == ["svg", "path"]
    assert set(root.attrib) == {"viewBox", "class"}
    assert root.tag == "{http://www.w3.org/2000/svg}svg"
    assert "<!" not in svg and "<?" not in svg
    assert not re.search(r"\bon\w+\s*=|href|script|javascript:|url\(", svg, re.IGNORECASE)
    assert matrix_of(svg) == expected_matrix(payload)
    # A different payload draws a different code, so the check above cannot pass on a fixed picture.
    assert matrix_of(connect_phone.render_svg(payload + "x")) != matrix_of(svg)


def test_the_error_correction_level_is_fixed():
    boosted = segno.make(SHORT_PAYLOAD, error="m", micro=False)

    assert boosted.error != "M"
    assert matrix_of(connect_phone.render_svg(SHORT_PAYLOAD)) == expected_matrix(SHORT_PAYLOAD)
    assert matrix_of(connect_phone.render_svg(SHORT_PAYLOAD)) != tuple(tuple(row) for row in boosted.matrix)
