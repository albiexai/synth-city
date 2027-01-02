"""Admins see that messages were sent and when, never their text (CV-R10, #2756)."""
from datetime import timedelta

import pytest
import pytest_asyncio

from app.config import settings
from app.models.database import AgentTeamPreset
from tests import auth_clients as callers
from tests.conversation.conftest import NOW
from tests.conversation.test_retention import message, store

ACTIVITY = f"{settings.api_v1_prefix}/conversation/activity"
pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]


@pytest_asyncio.fixture
async def app(sessions):
    with callers.gated_app(sessions) as gated:
        yield gated


async def test_activity_has_no_text_field(app, sessions):
    await store(sessions,
                message(1, days=1, body="synthetic secret", external_message_id="outside-1"),
                message(2, days=0, direction="out", speaker="supervisor", kind="final", state="queued"))
    async with sessions() as db, callers.admin(app, db) as admin:
        response = await admin.get(ACTIVITY)
    assert response.status_code == 200
    rows = response.json()
    assert [set(row) for row in rows] == 2 * [{"owner_user_id", "channel", "direction", "kind", "state", "created_at"}]
    assert [(row["owner_user_id"], row["direction"], row["kind"], row["state"]) for row in rows] == [
        (1, "out", "final", "queued"), (1, "in", "text", "delivered")]  # the newest first
    for hidden in ("synthetic", "outside-1", "R00001", "D1", "T1:A1"):
        assert hidden not in response.text


async def test_activity_comes_in_pages_of_50(app, sessions):
    await store(sessions, *[message(number, days=0, created_at=NOW + timedelta(seconds=number))
                            for number in range(1, 52)])
    async with sessions() as db, callers.admin(app, db) as admin:
        first, second = [(await admin.get(ACTIVITY, params={"page": page})).json() for page in (1, 2)]
        assert (await admin.get(ACTIVITY, params={"page": 0})).status_code == 422
    assert (len(first), len(second)) == (50, 1)


async def test_director_cannot_read_activity(app, sessions):
    async with sessions() as db:
        db.add(AgentTeamPreset(id=5, name="Team"))
        await db.commit()
        async with callers.director(app, db, 5) as director, callers.anonymous(app) as nobody:
            assert (await director.get(ACTIVITY)).status_code == 403
            assert (await nobody.get(ACTIVITY)).status_code == 401
    async with callers.emergency_key(app) as operator:
        assert (await operator.get(ACTIVITY)).status_code == 200


async def test_no_route_returns_a_body(app):
    """Walks the answers that each conversation route declares."""
    document = app.openapi()

    def names(node, seen):
        if isinstance(node, list):
            return set().union(*(names(item, seen) for item in node)) if node else set()
        if not isinstance(node, dict):
            return set()
        reference = node.get("$ref")
        if reference:
            if reference in seen:
                return set()
            return names(document["components"]["schemas"][reference.rsplit("/", 1)[1]], seen | {reference})
        found = set(node.get("properties", {}))
        return found.union(*(names(value, seen) for value in node.values()))

    answers = {
        (method, path): names([answer for code, answer in operation["responses"].items() if code.startswith("2")], set())
        for path, operations in document["paths"].items() if path.startswith(f"{settings.api_v1_prefix}/conversation")
        for method, operation in operations.items()}
    assert "owner_user_id" in answers[("get", ACTIVITY)]
    assert {route: fields & {"body", "text"} for route, fields in answers.items() if fields & {"body", "text"}} == {}
