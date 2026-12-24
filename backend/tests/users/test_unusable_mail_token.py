"""SI-A8 (#1292): a person's write that also carries an unknown, closed or stale Mail token is refused."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from app.config import settings
from app.models.database import AgentTeamPreset, FactoryAuditEvent, MailAgentSession, UserSession
from app.services.github_client import GithubUserProfile, github_client
from app.services.user_sessions import USER_SESSION_HEADER
from tests import auth_clients as callers
from tests.test_auth_clients import SLOT_ID, TEAM_ID, session_maker  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

API = settings.api_v1_prefix
TEAM = f"{API}/agent-teams/presets/{TEAM_ID}"
MAIL, KEY = "X-Synth-City-Session-Token", "X-Synth-City-Operator-Token"
CHANGE = {"description": "changed"}
REFUSED = {
    "unknown": (None, "session_token_invalid"),
    "closed": ({"closed_at": datetime(2026, 1, 1)}, "session_token_closed"),
    "offline": ({"mailbox_status": "offline"}, "session_token_stale"),
    "without a slot": ({"team_slot_id": None}, "session_token_stale"),  # A18's rule
    "without a pane": ({"bound_pane_pid": None}, "session_token_stale"),
}
PEOPLE = {
    "director": lambda app, db: callers.director(app, db, TEAM_ID),
    "local director": lambda app, db: callers.local_person(app, db, "member", directs=TEAM_ID),
    "emergency key": lambda app, db: callers.emergency_key(app),
}


def _answer(response):
    detail = response.json().get("detail") if response.status_code >= 400 else None
    return response.status_code, detail["code"] if isinstance(detail, dict) else detail


async def _token(agent, db, case):
    """The header of this agent's token after ``case`` happened to its session, or of a token nobody issued."""
    changes, _ = REFUSED[case]
    if changes is None:
        return {MAIL: "synthetic-token-nobody-issued"}
    await db.execute(update(MailAgentSession).values(**changes))
    await db.commit()
    return {MAIL: agent.headers[MAIL]}


async def _rejected(session_maker):  # noqa: F811
    async with session_maker() as db:
        return list(await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.action_outcome == "rejected").order_by(FactoryAuditEvent.id)))


async def _state(session_maker):  # noqa: F811
    """The team's description, and the last use of the person's session if there is one."""
    async with session_maker() as db:
        return (await db.scalar(select(AgentTeamPreset.description).where(AgentTeamPreset.id == TEAM_ID)),
                await db.scalar(select(UserSession.last_used_at)))


@pytest.mark.parametrize(("case", "person"), [
    *((case, "director") for case in REFUSED), ("closed", "local director"), ("closed", "emergency key"),
])
async def test_the_write_is_refused_and_changes_nothing(case, person, session_maker):  # noqa: F811
    code = REFUSED[case][1]
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, callers.agent(app, db, slot_id=SLOT_ID) as agent:
            async with PEOPLE[person](app, db) as caller:
                bad = await _token(agent, db, case)
                # Long enough ago that an accepted request renews the session.
                earlier = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=10)
                await db.execute(update(UserSession).values(last_used_at=earlier))
                await db.commit()
                before = await _state(session_maker)
                assert _answer(await caller.patch(TEAM, json=CHANGE, headers=bad)) == (401, code)
                assert await _state(session_maker) == before
                (event,) = await _rejected(session_maker)
                assert _answer(await caller.patch(TEAM, json=CHANGE)) == (200, None)
                description, last_use = await _state(session_maker)
    assert description == "changed" and (last_use is None or last_use > earlier)
    assert (event.source, event.action_outcome, event.sanitized_reason, event.team_preset_id) == (
        "director_action.update_preset", "rejected", code, TEAM_ID)
    assert (event.actor_kind, event.via, event.actor_session_id, event.actor_member_id) == ("operator", "api", None, None)
    credentials = {"director": "session", "local director": "local_signin", "emergency key": "emergency_key"}
    assert event.actor_credential == credentials[person] and event.actor_user_id is not None
    stored = " ".join(str(getattr(event, column.key)) for column in FactoryAuditEvent.__table__.columns)
    assert bad[MAIL] not in stored


async def test_the_refusal_comes_after_the_credential_and_before_the_role(session_maker):  # noqa: F811
    bad = {MAIL: "synthetic-token-nobody-issued"}
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, callers.anonymous(app) as nobody, callers.emergency_key(app) as key:
            async with callers.member(app, db) as member:
                assert _answer(await member.patch(TEAM, json=CHANGE)) == (403, "not_team_director")
                assert _answer(await member.post(f"{API}/projects", json={})) == (403, "admin_required")
                assert await _rejected(session_maker) == []
                # These callers have no valid credential of a person. They keep their answer and leave no event.
                for caller, headers, answer in (
                    (nobody, {}, "signin_required"),
                    (key, {KEY: "synthetic-wrong-key"}, "operator_token_invalid"),
                    (member, {KEY: "synthetic-wrong-key"}, "operator_token_invalid"),
                    (nobody, {USER_SESSION_HEADER: "synthetic-ended-session"}, "user_session_invalid"),
                ):
                    assert _answer(await caller.patch(TEAM, json=CHANGE, headers=bad | headers)) == (401, answer)
                assert await _rejected(session_maker) == []
                assert _answer(await member.patch(TEAM, json=CHANGE, headers=bad)) == (401, "session_token_invalid")
                refused = await member.post(f"{API}/projects", json={}, headers=bad)
                assert _answer(refused) == (401, "session_token_invalid")
    assert [event.sanitized_reason for event in await _rejected(session_maker)] == ["session_token_invalid"] * 2


async def test_a_usable_token_keeps_its_refusal(session_maker):  # noqa: F811
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, callers.agent(app, db, slot_id=SLOT_ID) as agent:
            async with callers.director(app, db, TEAM_ID) as director:
                for headers in ({}, {USER_SESSION_HEADER: director.headers[USER_SESSION_HEADER]}):
                    answer = _answer(await agent.patch(TEAM, json=CHANGE, headers=headers))
                    assert answer == (403, "director_action_not_via_mail")
    assert [event.sanitized_reason for event in await _rejected(session_maker)] == ["director_action_not_via_mail"] * 2


@pytest.mark.parametrize("case", ["unknown", "closed"])
async def test_a_read_is_not_refused(case, session_maker, monkeypatch):  # noqa: F811
    """``GET /users/github/{login}`` has the same admin guard as the writes. It answers with GitHub's profile."""
    async def look_up(*, login=None, access_token=None):
        return GithubUserProfile(71, login, "Fixture", "https://avatars.invalid/fixture", None)

    monkeypatch.setattr(github_client, "get_user_profile", look_up)
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, callers.agent(app, db, slot_id=SLOT_ID) as agent:
            async with callers.admin(app, db) as admin:
                bad = await _token(agent, db, case)
                assert _answer(await admin.get(f"{API}/users/github/octo-fixture", headers=bad)) == (200, None)
    assert await _rejected(session_maker) == []


async def test_a_route_that_admits_agents_keeps_its_own_refusal(session_maker):  # noqa: F811
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, callers.agent(app, db, slot_id=SLOT_ID) as agent:
            async with callers.director(app, db, TEAM_ID) as director:
                bad = await _token(agent, db, "closed")
                for caller in (agent, director):
                    answer = _answer(await caller.post(f"{TEAM}/plan-launch", json={}, headers=bad))
                    assert answer == (401, "session_token_closed")
    assert await _rejected(session_maker) == []
