"""The Step 1 resolver preserves existing operator and Mail decisions."""

import pytest
import pytest_asyncio
from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.v1.deps import operator_write_context
from app.config import settings
from app.database import Base
from app.models.database import FactoryAuditEvent, FactoryUser, MailAgentSession, MailTeamMember
from app.services import principal
from app.services.agent_mail_service import agent_mail_service

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

FAKE_KEY = "fake-principal-operator-key"
FAKE_MAIL = "fake-principal-mail-token"
WRONG_KEY = "fake-wrong-principal-key"


@pytest_asyncio.fixture
async def db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'principal.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session
    finally:
        await engine.dispose()


def _request(*, key=None, session=None, origin=None):
    headers = ((b"x-synth-city-operator-token", key), (b"x-synth-city-session-token", session), (b"origin", origin))
    return Request({"type": "http", "headers": [(name, value.encode()) for name, value in headers if value is not None]})


async def _resolve(request, db):
    context = await operator_write_context(
        origin=request.headers.get("origin"),
        x_synth_city_session_token=request.headers.get("x-synth-city-session-token"),
        db=db,
    )
    return await principal.resolve_principal(request, db, context, source="principal.test")


@pytest.mark.parametrize("stored_role", ["admin", "member"])
async def test_valid_operator_key_resolves_bootstrap_admin(db, monkeypatch, stored_role):
    monkeypatch.setattr(settings, "operator_token", FAKE_KEY)
    user = FactoryUser(display_name="Director", role=stored_role, is_bootstrap=True)
    db.add(user)
    await db.commit()
    resolved = await _resolve(_request(key=FAKE_KEY, origin=settings.cors_origins[0]), db)
    assert resolved == principal.Principal(user.id, "admin", "emergency_key", "ui")


@pytest.mark.parametrize(("configured", "presented", "status", "detail"), [
    pytest.param(FAKE_KEY, None, 401, "operator_token_required", id="missing"),
    pytest.param(FAKE_KEY, WRONG_KEY, 401, "operator_token_invalid", id="wrong"),
    pytest.param("", None, 503, "operator_token_unconfigured", id="unconfigured"),
])
async def test_operator_refusal_codes(db, monkeypatch, configured, presented, status, detail):
    monkeypatch.setattr(settings, "operator_token", configured)
    with pytest.raises(HTTPException) as failure:
        await _resolve(_request(key=presented), db)
    assert (failure.value.status_code, failure.value.detail) == (status, detail)
    assert await db.scalar(select(FactoryUser.id)) is None


@pytest.mark.parametrize(("configured", "presented", "actor_kind"), [
    pytest.param(FAKE_KEY, FAKE_KEY, "operator", id="valid"),
    pytest.param(FAKE_KEY, WRONG_KEY, "member", id="wrong"),
    pytest.param(FAKE_KEY, None, "member", id="missing"),
    pytest.param("", None, "member", id="unconfigured"),
])
async def test_mail_session_is_refused_and_audited_before_key_checks(db, monkeypatch, configured, presented, actor_kind):
    monkeypatch.setattr(settings, "operator_token", configured)
    member = MailTeamMember(identity_key="principal-fixture", display_name="Fixture", repo_id="fixture",
                            repo_path="/fixture", repo_name="fixture")
    db.add(member)
    await db.flush()
    session = MailAgentSession(member_id=member.id, source="mcp", session_key="principal-fixture",
                               mailbox_status="connected",
                               capability_token_hash=agent_mail_service.hash_capability_token(FAKE_MAIL))
    db.add(session)
    await db.commit()
    session_id, member_id = session.id, member.id
    with pytest.raises(HTTPException) as failure:
        await _resolve(_request(key=presented, session=FAKE_MAIL), db)
    assert (failure.value.status_code, failure.value.detail["code"]) == (403, "director_action_not_via_mail")
    event = (await db.scalars(select(FactoryAuditEvent))).one()
    assert (event.actor_kind, event.via, event.actor_session_id, event.action_outcome, event.source) == (
        actor_kind, "mail_tool", session_id, "rejected", "principal.test",
    )
    assert event.actor_member_id == (member_id if actor_kind == "member" else None)
    assert await db.scalar(select(FactoryUser.id)) is None


async def test_injected_member_source_is_honoured(db, monkeypatch):
    member = FactoryUser(display_name="Fixture member", role="member", is_bootstrap=False)
    db.add(member)
    await db.commit()
    expected = principal.Principal(member.id, "member", "emergency_key", "api")

    async def injected_source(_request, _db):
        return expected

    monkeypatch.setattr(principal, "PRINCIPAL_SOURCES", [*principal.PRINCIPAL_SOURCES, injected_source])
    assert await _resolve(_request(), db) == expected
