"""Exercise the new authority dependencies on isolated routes."""

from urllib.parse import quote

import pytest
import pytest_asyncio
from fastapi import APIRouter, Depends, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.v1.deps import (
    require_admin,
    require_any_user,
    require_mail_session_or_team_director,
    require_route_authority,
    require_settings_admin,
    require_team_director,
)
from app.api.v1.route_authority import ROUTE_AUTHORITY, Authority
from app.config import settings
from app.database import Base, get_db
from app.models.database import (
    AgentTeamPreset,
    FactoryAuditEvent,
    FactoryUser,
    GithubWorkspace,
    MailAgentSession,
    MailTeamMember,
    TeamDirector,
    TeamGithubScope,
)
from app.services import principal
from app.services.agent_mail_service import agent_mail_service

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

OPERATOR = {"x-synth-city-operator-token": "fixture-key"}
WRONG_KEY = {"x-synth-city-operator-token": "fixture-wrong-key"}
MAIL = {"x-synth-city-session-token": "fixture-mail"}
MEMBER = {"x-fixture-user": "member"}
ADMIN = {"x-fixture-user": "admin"}
SCOPE = (("scope", "scope_id"),)
USER_IDS = {"member": 7, "admin": 8}


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def client(db, monkeypatch):
    monkeypatch.setattr(settings, "operator_token", OPERATOR["x-synth-city-operator-token"])
    db.add_all([
        AgentTeamPreset(id=1, name="A"), AgentTeamPreset(id=2, name="B"),
        FactoryUser(id=USER_IDS["member"], display_name="Member", role="member"),
        FactoryUser(id=USER_IDS["admin"], display_name="Admin", role="admin"),
        MailTeamMember(id=1, identity_key="fixture", display_name="Fixture",
                       repo_id="fixture", repo_path="/fixture", repo_name="fixture"),
    ])
    await db.flush()
    db.add_all([
        TeamDirector(preset_id=1, user_id=USER_IDS["member"]),
        TeamGithubScope(id=11, preset_id=1, repo_owner="test", repo_name="a", repo_path="/a"),
        TeamGithubScope(id=12, preset_id=2, repo_owner="test", repo_name="b", repo_path="/b"),
        MailAgentSession(id=1, member_id=1, source="mcp", session_key="fixture", mailbox_status="connected",
                         capability_token_hash=agent_mail_service.hash_capability_token(MAIL["x-synth-city-session-token"])),
    ])
    await db.flush()
    db.add_all([
        GithubWorkspace(id=21, scope_id=12, path="/test/b"),
        GithubWorkspace(id=22, scope_id=11, path="/test/a"),
    ])
    await db.commit()

    async def injected_source(request, _db):
        role = request.headers.get("x-fixture-user")
        if role in USER_IDS:
            return principal.Principal(USER_IDS[role], role, "emergency_key", "api")
        return None

    monkeypatch.setattr(principal, "PRINCIPAL_SOURCES", [*principal.PRINCIPAL_SOURCES, injected_source])
    app = FastAPI()

    async def override_db():
        yield db

    app.dependency_overrides[get_db] = override_db

    @app.post("/scope/{scope_id}")
    async def scope(scope_id: int, acting=Depends(require_team_director(SCOPE))):
        if await db.get(TeamGithubScope, scope_id) is None:
            raise HTTPException(404, "fixture_scope_missing")
        return {"role": acting.role}

    @app.post("/admin", dependencies=[Depends(require_admin("START"))])
    async def admin():
        return {"ok": True}

    @app.post("/user")
    async def user(acting=Depends(require_any_user())):
        return {"role": acting.role}

    @app.get("/settings")
    @app.post("/settings")
    async def change_settings(acting=Depends(require_settings_admin())):
        return {"role": acting.role if acting is not None else None}

    @app.post("/mixed/{scope_id}")
    async def mixed(scope_id: int, acting=Depends(require_mail_session_or_team_director(SCOPE))):
        if isinstance(acting, MailAgentSession):
            return {"session": acting.id}
        return {"role": acting.role}

    synthetic = APIRouter()

    @synthetic.post("/scopes/{scope_id}/workspaces/{workspace_id}")
    async def scoped_workspace(scope_id: int, workspace_id: int):
        return {"scope": scope_id, "workspace": workspace_id}

    @synthetic.post("/open")
    async def open_write():
        return {"ok": True}

    @synthetic.post("/inline")
    async def inline_write():
        return {"ok": True}

    @synthetic.get("/public")
    async def public_read():
        return {"ok": True}

    @synthetic.post("/unlisted")
    async def unlisted_write():
        return {"ok": True}

    app.include_router(synthetic, prefix="/mounted", dependencies=[Depends(require_route_authority)])
    monkeypatch.setitem(ROUTE_AUTHORITY, ("POST", "/mounted/scopes/{scope_id}/workspaces/{workspace_id}"),
                        Authority("team_director", (*SCOPE, ("workspace", "workspace_id")), confirm="APPLY"))
    monkeypatch.setitem(ROUTE_AUTHORITY, ("POST", "/mounted/open"), Authority("open"))
    monkeypatch.setitem(ROUTE_AUTHORITY, ("POST", "/mounted/inline"), Authority("admin", inline=True))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as test_client:
        yield test_client


def _failure(response):
    detail = response.json().get("detail")
    return response.status_code, detail["code"] if isinstance(detail, dict) else detail


async def test_team_director_checked_for_the_target_team(client):
    accepted = await client.post("/scope/11", headers=MEMBER)
    assert accepted.json() == {"role": "member"}
    for path, headers in (("/scope/12", MEMBER), ("/scope/11", ADMIN)):
        assert _failure(await client.post(path, headers=headers)) == (403, "not_team_director")
    assert (await client.post("/scope/12", headers=OPERATOR)).json() == {"role": "admin"}


@pytest.mark.parametrize("scope_id", ["11", "011", "+11", " 11 ", "11.0"])
async def test_equivalent_route_integers_have_one_membership_decision(client, scope_id):
    path = "/scope/" + quote(scope_id, safe="")
    assert (await client.post(path, headers=MEMBER)).json() == {"role": "member"}
    assert _failure(await client.post(path, headers=ADMIN)) == (403, "not_team_director")


async def test_emergency_key_does_not_depend_on_a_director_assignment(client, db):
    assert (await client.post("/user", headers=OPERATOR)).json() == {"role": "admin"}
    bootstrap_id = await db.scalar(select(FactoryUser.id).where(FactoryUser.is_bootstrap.is_(True)))
    assignment = await db.get(TeamDirector, (2, bootstrap_id))
    await db.delete(assignment)
    await db.commit()
    assert (await client.post("/scope/12", headers=OPERATOR)).json() == {"role": "admin"}


async def test_missing_and_invalid_targets_keep_existing_handler_answers_for_admin(client):
    for scope_id in ("999", "abc", "9" * 30):
        assert _failure(await client.post(f"/scope/{scope_id}", headers=MEMBER)) == (403, "not_team_director")
    assert _failure(await client.post("/scope/999", headers=ADMIN)) == (404, "fixture_scope_missing")
    assert (await client.post("/scope/abc", headers=ADMIN)).status_code == 422


async def test_confirmation_follows_credentials_and_role_checks(client):
    assert _failure(await client.post("/admin", headers=MAIL | WRONG_KEY)) == (403, "director_action_not_via_mail")
    assert _failure(await client.post("/admin", headers=WRONG_KEY)) == (401, "operator_token_invalid")
    assert _failure(await client.post("/admin", headers=MEMBER)) == (403, "admin_required")
    assert _failure(await client.post("/admin", headers=OPERATOR, content=b"not json")) == (
        400, "director_confirmation_required",
    )
    assert (await client.post("/admin", headers=OPERATOR, json={"confirm": "START"})).json() == {"ok": True}


async def test_any_user_guard_accepts_members_and_requires_identity(client):
    assert (await client.post("/user", headers=MEMBER)).json() == {"role": "member"}
    assert _failure(await client.post("/user")) == (401, "operator_token_required")


@pytest.mark.parametrize(("path", "key", "actor"), [
    ("/scope/11", OPERATOR, "operator"),
    ("/admin", WRONG_KEY, "member"),
    ("/settings", OPERATOR, "operator"),
])
async def test_resolver_backed_guards_refuse_and_attribute_current_mail(client, db, path, key, actor):
    assert _failure(await client.post(path, headers=MAIL | key)) == (403, "director_action_not_via_mail")
    event = (await db.scalars(select(FactoryAuditEvent))).one()
    name = {"/scope/11": "scope", "/admin": "admin", "/settings": "change_settings"}[path]
    assert (event.source, event.actor_kind, event.via, event.actor_session_id, event.action_outcome) == (
        f"director_action.{name}", actor, "mail_tool", 1, "rejected",
    )
    assert event.actor_member_id == (1 if actor == "member" else None)


async def test_settings_without_an_operator_key_are_open(client, db, monkeypatch):
    assert _failure(await client.post("/settings", headers=MEMBER)) == (403, "admin_required")
    monkeypatch.setattr(settings, "operator_token", "")
    assert (await client.post("/settings")).json() == {"role": None}
    assert (await client.post("/settings", headers=MAIL)).json() == {"role": None}
    assert (await db.scalars(select(FactoryAuditEvent))).all() == []
    invalid_mail = {"x-synth-city-session-token": "fixture-invalid-mail"}
    assert _failure(await client.post("/settings", headers=invalid_mail)) == (401, "session_token_invalid")
    assert (await client.get("/settings", headers=invalid_mail)).json() == {"role": None}
    event = (await db.scalars(select(FactoryAuditEvent))).one()
    assert (event.source, event.actor_kind, event.actor_user_id, event.via, event.action_outcome,
            event.sanitized_reason) == (
        "director_action.change_settings", "operator", None, "api", "rejected", "session_token_invalid")
    assert _failure(await client.post("/admin")) == (503, "operator_token_unconfigured")


async def test_mixed_guard_preserves_mail_and_checks_direct_users(client):
    assert (await client.post("/mixed/12", headers=MAIL | OPERATOR)).json() == {"session": 1}
    assert (await client.post("/mixed/11", headers=MEMBER)).json() == {"role": "member"}
    assert _failure(await client.post("/mixed/12", headers=MEMBER)) == (403, "not_team_director")
    invalid_mail = {"x-synth-city-session-token": "fixture-invalid-mail"}
    assert _failure(await client.post("/mixed/11", headers=invalid_mail | OPERATOR)) == (401, "session_token_invalid")


async def test_table_dependency_applies_all_targets_and_confirmation(client):
    route = "/mounted/scopes/11/workspaces/21"
    assert _failure(await client.post(route, headers=MEMBER, json={"confirm": "APPLY"})) == (
        403, "not_team_director",
    )
    matching = await client.post("/mounted/scopes/11/workspaces/22", headers=MEMBER, json={"confirm": "APPLY"})
    assert matching.json() == {"scope": 11, "workspace": 22}
    assert _failure(await client.post(route, headers=OPERATOR)) == (400, "director_confirmation_required")
    route_b = "/mounted/scopes/12/workspaces/21"
    result = await client.post(route_b, headers=OPERATOR, json={"confirm": "APPLY"})
    assert result.json() == {"scope": 12, "workspace": 21}


async def test_table_dependency_preserves_open_inline_and_unlisted_reads(client):
    assert (await client.post("/mounted/open")).json() == {"ok": True}
    assert (await client.post("/mounted/inline")).json() == {"ok": True}
    assert (await client.get("/mounted/public")).json() == {"ok": True}


async def test_table_dependency_refuses_unlisted_writes(client):
    assert _failure(await client.post("/mounted/unlisted", headers=OPERATOR)) == (
        500, "Route authority is not configured",
    )
