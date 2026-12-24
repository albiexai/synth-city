"""The callers of the real app, for tests that run with sign-in required (#2651, SI-C0).

Each caller is an async context manager that yields an ``httpx.AsyncClient`` with that caller's real header. ``db`` is
an ``AsyncSession``: the helper commits the rows it makes. None of them overrides a dependency. There is no helper
called ``client``, ``signed_in`` or ``authed``: a test must say who it is.

    with gated_app(session_maker) as app:
        async with session_maker() as db, member(app, db) as caller:
            await caller.get(...)
"""
from contextlib import asynccontextmanager, contextmanager
from itertools import count
from secrets import token_urlsafe
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient

from app import database, main
from app.config import settings
from app.models.database import AgentTeamSlot, FactoryUser, MailAgentSession, MailTeamMember, TeamDirector
from app.services.agent_mail_service import agent_mail_service
from app.services.user_sessions import USER_SESSION_HEADER, create_session
from app.utils import peer_process

EMERGENCY_KEY = "synthetic-emergency-key"
# A made-up pane: the pid is above Linux's limit, so no test depends on a process of this host.
_PANE = (2**30, "auth-clients-pane")
_serial = count(1)


@contextmanager
def gated_app(session_maker):
    """The real app, with both ways to the database on ``session_maker``. It starts no background work.

    Routes take their session from the ``get_db`` override. The read gate, the mobile middleware and the terminal
    checks use ``database.AsyncSessionLocal``. A module that imported that name keeps its own.
    """
    async def get_db():
        async with session_maker() as db:
            yield db
            await db.commit()

    with patch.dict(main.app.dependency_overrides, {database.get_db: get_db}):
        with patch.object(database, "AsyncSessionLocal", session_maker):
            yield main.app


@asynccontextmanager
async def _caller(app, headers=None):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers) as caller:
        yield caller


@asynccontextmanager
async def anonymous(app):
    """Nobody: no credential."""
    async with _caller(app) as caller:
        yield caller


@asynccontextmanager
async def _person(app, db, role, *, directs=None):
    number = next(_serial)
    user = FactoryUser(github_login=f"fixture-{role}-{number}", display_name=f"Fixture {role} {number}", role=role)
    db.add(user)
    await db.flush()
    if directs is not None:
        db.add(TeamDirector(preset_id=directs, user_id=user.id))
    token = await create_session(db, user.id, "browser", None)
    await db.commit()
    async with _caller(app, {USER_SESSION_HEADER: token}) as caller:
        yield caller


def member(app, db):
    """Signed in, role member, directs nothing."""
    return _person(app, db, "member")


def director(app, db, preset_id):
    """Signed in, role member, directs only this team."""
    return _person(app, db, "member", directs=preset_id)


def admin(app, db):
    """Signed in, role admin, directs nothing: an admin is not a Director."""
    return _person(app, db, "admin")


@asynccontextmanager
async def emergency_key(app):
    """Sets an emergency key for as long as the caller lives, and sends it."""
    with patch.object(settings, "operator_token", EMERGENCY_KEY):
        async with _caller(app, {"X-Synth-City-Operator-Token": EMERGENCY_KEY}) as caller:
            yield caller


def _made_up_pane_is_alive(real):
    return lambda pid, start: True if (pid, start) == _PANE else real(pid, start)


@asynccontextmanager
async def agent(app, db, *, slot_id):
    """An agent's Mail token, bound to this slot by a live pane. It carries no user credential."""
    slot = await db.get_one(AgentTeamSlot, slot_id)
    name = f"auth-client-{next(_serial)}"
    mate = MailTeamMember(
        identity_key=name, display_name=slot.display_name, repo_id=slot.repo_id, repo_path=slot.repo_path,
        repo_name=slot.repo_name, team_preset_id=slot.preset_id, team_slot_id=slot.id, role=slot.role,
    )
    db.add(mate)
    await db.flush()
    token = token_urlsafe(32)
    db.add(MailAgentSession(
        member_id=mate.id, source="mcp", session_key=name, team_preset_id=slot.preset_id, team_slot_id=slot.id,
        capability_token_hash=agent_mail_service.hash_capability_token(token),
        bound_pane_pid=_PANE[0], bound_pane_proc_start=_PANE[1],
    ))
    await db.commit()
    with patch.object(peer_process, "pane_is_alive", _made_up_pane_is_alive(peer_process.pane_is_alive)):
        with patch.object(peer_process, "pane_is_alive_strict",
                          _made_up_pane_is_alive(peer_process.pane_is_alive_strict)):
            async with _caller(app, {"X-Synth-City-Session-Token": token}) as caller:
                yield caller
