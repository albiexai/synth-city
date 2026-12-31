"""#3675: the Supervisors that a person's teams have, for the Supervisor page."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.database import (
    AgentTeamPreset, FactoryUser, MailExternalActor, SupervisorSession, TeamDirector, TeamGithubScope,
)
from tests import auth_clients

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

URL = "/api/v1/supervisor-sessions/teams"
FIELDS = {"preset_id", "team_name", "supervisor_name", "is_default", "external", "status", "checked_at",
          "next_check_at", "taken"}


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _team(db, team_id, *, actor_id=None, source="team", via="token", checked=5, promised=30):
    """A team, with its binding. ``checked`` is minutes ago, ``promised`` minutes from now."""
    bound = {} if actor_id is None else {
        "supervisor_actor_id": actor_id, "supervisor_binding_source": source, "supervisor_checkin_via": via,
        "supervisor_checked_at": _now() - timedelta(minutes=checked),
        "supervisor_next_check_at": _now() + timedelta(minutes=promised), "supervisor_grace_seconds": 600,
        "supervisor_note": "private-note",
    }
    db.add(AgentTeamPreset(id=team_id, name=f"Team {team_id}", **bound))


async def _actor(db, actor_id, *, owner=None, revoked=None):
    db.add(MailExternalActor(id=actor_id, actor_key=f"key-{actor_id}", display_name=f"Watcher {actor_id}",
                             token_hash="fake-token-hash", owner_user_id=owner, revoked_at=revoked))


async def _rows(app, db):
    async with auth_clients.member(app, db) as caller:
        response = await caller.get(URL)
    assert response.status_code == 200, response.text
    return {row["preset_id"]: row for row in response.json()["teams"]}


async def test_each_team_supervisor_with_its_kind_and_state(db):  # noqa: F811
    """An external, a late external, a default and a managed Supervisor. A team without one has no row."""
    db.add(FactoryUser(id=900, display_name="Owner", role="admin"))
    for actor_id in (1, 2, 3):
        await _actor(db, actor_id, owner=900 if actor_id == 3 else None)
    await _team(db, 1, actor_id=1)
    await _team(db, 2, actor_id=2, checked=20, promised=-2)
    await _team(db, 3, actor_id=1, source="factory")
    await _team(db, 4, actor_id=3, via="pane")
    await _team(db, 5)
    await db.flush()
    db.add(TeamGithubScope(id=1, preset_id=4, repo_owner="o", repo_name="r", repo_path="/nowhere"))
    await db.flush()
    db.add(SupervisorSession(actor_id=3, owner_user_id=900, preset_id=4, scope_id=1, provider="claude-code",
                             state="running"))
    await db.commit()

    with auth_clients.gated_app(async_sessionmaker(db.bind, expire_on_commit=False)) as app:
        rows = await _rows(app, db)

    assert {team: (row["supervisor_name"], row["external"], row["is_default"], row["status"])
            for team, row in rows.items()} == {
        1: ("Watcher 1", True, False, "healthy"),
        2: ("Watcher 2", True, False, "late"),
        3: ("Watcher 1", True, True, "healthy"),
        4: ("Watcher 3", False, False, "healthy"),
    }
    assert all(set(row) == FIELDS and row["checked_at"].endswith("Z") for row in rows.values())


@pytest.mark.parametrize(("state", "via", "checked", "external"), [
    ("stopped", "pane", 5, False),   # a managed Supervisor that is stopped stays managed
    ("stopped", "token", 90, False),  # a check-in from before the last factory session proves nothing
    ("stopped", "token", 5, True),   # after the session, its owner runs it outside again
    ("running", "token", 5, False),
])
async def test_a_factory_session_decides_who_is_external(db, state, via, checked, external):  # noqa: F811
    db.add(FactoryUser(id=900, display_name="Owner", role="member"))
    await _actor(db, 1, owner=900)
    await _team(db, 1, actor_id=1, via=via, checked=checked)
    await db.flush()
    db.add(TeamGithubScope(id=1, preset_id=1, repo_owner="o", repo_name="r", repo_path="/nowhere"))
    await db.flush()
    db.add(SupervisorSession(actor_id=1, owner_user_id=900, preset_id=1, scope_id=1, provider="claude-code",
                             state=state, created_at=_now() - timedelta(minutes=60),
                             ended_at=_now() if state == "stopped" else None))
    await db.commit()

    with auth_clients.gated_app(async_sessionmaker(db.bind, expire_on_commit=False)) as app:
        assert (await _rows(app, db))[1]["external"] is external


async def test_taken_follows_what_a_launch_of_this_person_would_refuse(db):  # noqa: F811
    """The person's own Supervisor and a default one leave the team free. Another one, or a revoked one, takes it."""
    with auth_clients.gated_app(async_sessionmaker(db.bind, expire_on_commit=False)) as app:
        await _team(db, 1)
        await db.commit()
        async with auth_clients.director(app, db, 1) as caller:
            me = await db.scalar(select(TeamDirector.user_id))
            await _actor(db, 1, owner=me)
            await _actor(db, 2)
            await _actor(db, 3, owner=me, revoked=_now())
            await _team(db, 2, actor_id=1)
            await _team(db, 3, actor_id=2)
            await _team(db, 4, actor_id=2, source="factory")
            await _team(db, 5, actor_id=3)
            await db.commit()
            rows = (await caller.get(URL)).json()["teams"]
        assert {row["preset_id"]: row["taken"] for row in rows} == {2: False, 3: True, 4: False, 5: True}
        async with auth_clients.anonymous(app) as nobody:
            assert (await nobody.get(URL)).status_code == 401
