from datetime import UTC, datetime

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models.base import Base
from app.models.database import FACTORY_BOOTSTRAP_INDEX, AgentTeamPreset, FactoryUser, TeamDirector
from app.services.installation.checks import multi_user
from app.services.installation.engine import CheckContext, run_checks
from app.services.installation.layout import InstallationLayout, LayoutResult

FIRST_ADMIN = "users.first_admin"
TEAM_DIRECTORS = "users.every_team_has_director"
SIGNIN_CONFIGURED = "signin.configured"
SIGNIN_ALLOWLIST = "signin.allowlist"
OPERATOR_KEY = "users.operator_key_present"

OFF = {
    "github_oauth_client_id": "",
    "github_oauth_client_secret": "",
    "github_oauth_base_url": "https://github.com",
    "github_device_flow_enabled": False,
    "operator_token": "",
    "synth_city_public_url": "",
    "mail_capability_tokens_required": False,
    "test_instance": True,
    "signin_required": False,
}
SIGNIN = {
    **OFF,
    "github_oauth_client_id": "fake-oauth-client",
    "github_oauth_client_secret": "fake-oauth-secret",
    "operator_token": "fake-operator-key",
    "synth_city_public_url": "https://factory.example",
    "mail_capability_tokens_required": True,
}


@pytest_asyncio.fixture
async def check_database(tmp_path):
    database = create_async_engine("sqlite+aiosqlite:///:memory:")
    layout = InstallationLayout(
        mode="quick_start", controller_user="controller", agent_user="agent", shared_group=None,
        install_root=tmp_path, state_dir=tmp_path, work_root=tmp_path,
        controller_unit=None, tmux_unit=None, wsl=False,
    )
    ctx = CheckContext(
        LayoutResult(layout, "derived", None, []), settings, datetime.now(UTC),
        async_sessionmaker(database), False,
    )
    try:
        yield database, ctx
    finally:
        await database.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("users", "state"), [
    pytest.param([("admin", True, False), ("member", False, False)], "pass", id="one-bootstrap-admin"),
    pytest.param([], "fail", id="empty"),
    pytest.param([("admin", False, False)], "fail", id="ordinary-admin"),
    pytest.param([("member", True, False)], "fail", id="bootstrap-member"),
    pytest.param([("admin", True, True)], "fail", id="removed-bootstrap-admin"),
    pytest.param([("admin", True, False), ("admin", True, False)], "fail", id="duplicate-bootstrap-admins"),
])
async def test_first_admin_present_passes(check_database, users, state):
    database, ctx = check_database
    async with database.begin() as connection:
        await connection.run_sync(FactoryUser.__table__.create)
        if sum(bootstrap for _, bootstrap, _ in users) > 1:
            await connection.run_sync(FACTORY_BOOTSTRAP_INDEX.drop)
    async with ctx.session_factory() as session:
        session.add_all([
            FactoryUser(
                display_name="Fake user name", role=role, is_bootstrap=bootstrap,
                removed_at=datetime(2026, 12, 1) if removed else None,
            )
            for role, bootstrap, removed in users
        ])
        await session.commit()

    [result] = await run_checks(ctx, ids={FIRST_ADMIN})

    assert result.state == state
    assert "Fake user name" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_team_without_director_fails_with_preset_subjects(check_database):
    database, ctx = check_database
    async with database.begin() as connection:
        await connection.run_sync(
            Base.metadata.create_all,
            tables=[AgentTeamPreset.__table__, FactoryUser.__table__, TeamDirector.__table__],
        )
    async with ctx.session_factory() as session:
        staffed = AgentTeamPreset(name="Fake staffed team", autonomy_enabled=True)
        unstaffed = AgentTeamPreset(name="Fake unstaffed team", autonomy_enabled=False)
        director = FactoryUser(display_name="Fake Director name", role="member")
        session.add_all([staffed, unstaffed, director])
        await session.flush()
        staffed_id, unstaffed_id = staffed.id, unstaffed.id
        session.add(TeamDirector(preset_id=staffed_id, user_id=director.id))
        await session.commit()

    results = await run_checks(ctx, ids={TEAM_DIRECTORS})

    assert [(result.subject, result.state) for result in results] == [
        (f"preset:{staffed_id}", "pass"),
        (f"preset:{unstaffed_id}", "fail"),
    ]
    for result in results:
        assert "Fake " not in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize(("missing_tables", "unknown_ids"), [
    pytest.param(
        {"factory_users", "team_directors"}, {FIRST_ADMIN, TEAM_DIRECTORS}, id="pre-step-1",
    ),
    pytest.param({"factory_users"}, {FIRST_ADMIN}, id="missing-users"),
    pytest.param({"team_directors"}, {TEAM_DIRECTORS}, id="missing-assignments"),
    pytest.param({"agent_team_presets"}, {TEAM_DIRECTORS}, id="missing-presets"),
])
async def test_pre_step1_database_is_unknown(check_database, missing_tables, unknown_ids):
    database, ctx = check_database
    tables = [model.__table__ for model in (AgentTeamPreset, FactoryUser, TeamDirector)]
    async with database.begin() as connection:
        await connection.run_sync(
            Base.metadata.create_all, tables=[table for table in tables if table.name not in missing_tables],
        )

    results = await run_checks(ctx, ids=unknown_ids)

    assert {(result.id, result.subject, result.state) for result in results} == {
        (check_id, None, "unknown") for check_id in unknown_ids
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("operator_token", ["", "fake-single-user-key"])
async def test_signin_off_by_default_passes(check_database, operator_token):
    _, ctx = check_database
    ctx.settings = settings.model_copy(update={**OFF, "operator_token": operator_token})

    results = await run_checks(ctx, ids={SIGNIN_CONFIGURED, SIGNIN_ALLOWLIST, OPERATOR_KEY})
    rows = {row.id: row for row in results}

    assert rows[SIGNIN_CONFIGURED].state == rows[SIGNIN_ALLOWLIST].state == "pass"
    assert rows[SIGNIN_CONFIGURED].evidence == {"state": "off"}
    assert rows[OPERATOR_KEY].severity == "recommended"
    assert rows[OPERATOR_KEY].state == ("pass" if operator_token else "warn")


@pytest.mark.asyncio
@pytest.mark.parametrize(("field", "missing", "label"), [
    ("github_oauth_client_id", "", "OAuth client ID"),
    ("github_oauth_client_secret", "", "OAuth secret"),
    ("operator_token", "", "operator key"),
    ("synth_city_public_url", "", "public URL"),
    ("mail_capability_tokens_required", False, "Mail capability tokens"),
])
async def test_partial_oauth_config_fails_naming_missing_part(check_database, field, missing, label):
    _, ctx = check_database
    ctx.settings = settings.model_copy(update={**SIGNIN, "github_device_flow_enabled": True, field: missing})

    rows = {row.id: row for row in await run_checks(ctx, ids={SIGNIN_CONFIGURED, OPERATOR_KEY})}
    result = rows[SIGNIN_CONFIGURED]

    assert result.state == "fail"
    assert label in result.summary
    assert rows[OPERATOR_KEY].severity == "required"
    assert rows[OPERATOR_KEY].state == ("fail" if field == "operator_token" else "pass")
    assert "fake-oauth-secret" not in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize(("field", "value"), [
    ("github_oauth_client_id", "fake-oauth-client"),
    ("github_oauth_client_secret", "fake-oauth-secret"),
    ("github_oauth_base_url", "https://oauth.example"),
    ("github_device_flow_enabled", True),
])
async def test_any_oauth_setting_requires_operator_key(check_database, field, value):
    _, ctx = check_database
    ctx.settings = settings.model_copy(update={**OFF, field: value})

    rows = {row.id: row for row in await run_checks(ctx, ids={SIGNIN_CONFIGURED, OPERATOR_KEY})}

    assert rows[SIGNIN_CONFIGURED].state == "fail"
    assert (rows[OPERATOR_KEY].state, rows[OPERATOR_KEY].severity) == ("fail", "required")


@pytest.mark.asyncio
@pytest.mark.parametrize(("user", "state"), [
    pytest.param(None, "fail", id="empty"),
    pytest.param({"is_bootstrap": True}, "fail", id="unclaimed-bootstrap"),
    pytest.param({"github_login": ""}, "fail", id="empty-login"),
    pytest.param({"github_user_id": 321, "removed_at": datetime(2026, 12, 1)}, "fail", id="removed"),
    pytest.param({"github_login": "fixture-login", "removed_at": datetime(2026, 12, 1)}, "fail", id="removed-login"),
    pytest.param({"github_user_id": 321}, "pass", id="pinned"),
    pytest.param({"github_login": "fixture-login"}, "pass", id="login-only"),
    pytest.param({"github_login": "fixture-login", "is_bootstrap": True}, "pass", id="claimed-bootstrap"),
])
async def test_signin_on_empty_allowlist_fails(check_database, user, state):
    database, ctx = check_database
    ctx.settings = settings.model_copy(update=SIGNIN)
    async with database.begin() as connection:
        await connection.run_sync(FactoryUser.__table__.create)
    if user is not None:
        async with ctx.session_factory() as session:
            session.add(FactoryUser(display_name="Private fixture user", role="admin", **user))
            await session.commit()

    rows = {row.id: row for row in await run_checks(ctx, ids={SIGNIN_CONFIGURED, SIGNIN_ALLOWLIST})}

    assert rows[SIGNIN_CONFIGURED].state == "pass"
    assert rows[SIGNIN_CONFIGURED].evidence == {"state": "on"}
    assert rows[SIGNIN_ALLOWLIST].state == state
    if state == "fail":
        assert rows[SIGNIN_ALLOWLIST].fix.text.startswith("Use the operator key")
    result = rows[SIGNIN_ALLOWLIST].model_dump_json()
    assert "Private fixture user" not in result
    assert "fixture-login" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize(("changes", "state", "named"), [
    pytest.param(OFF, "pass", "not set up", id="nothing-set"),
    pytest.param({**OFF, "synth_city_public_url": "https://factory.example"}, "pass", "not set up", id="address-only"),
    pytest.param({**OFF, "github_oauth_client_id": "a"}, "warn", "usable: OAuth secret, public URL", id="client"),
    pytest.param({**SIGNIN, "github_oauth_client_secret": "  "}, "warn", "usable: OAuth secret", id="blank-secret"),
    pytest.param({**SIGNIN, "synth_city_public_url": "http://a.example"}, "warn", "usable: public URL", id="address"),
    pytest.param(SIGNIN, "pass", "GitHub sign-in is available", id="available"),
    pytest.param({**SIGNIN, "github_device_flow_enabled": True}, "unknown", "device flow", id="device-flow-offline"),
])
async def test_required_signin_needs_neither_github_nor_an_emergency_key(check_database, changes, state, named):
    database, ctx = check_database
    ctx.settings = settings.model_copy(update={**changes, "operator_token": "", "signin_required": True})
    async with database.begin() as connection:
        await connection.run_sync(FactoryUser.__table__.create)

    rows = {row.id: row for row in await run_checks(ctx, ids={SIGNIN_CONFIGURED, SIGNIN_ALLOWLIST, OPERATOR_KEY})}

    assert rows[SIGNIN_CONFIGURED].state == state
    summary = rows[SIGNIN_CONFIGURED].summary
    assert summary.endswith(named) if state == "warn" else named in summary
    assert rows[OPERATOR_KEY].state == "pass"
    assert rows[OPERATOR_KEY].summary == "No emergency key. Local sign-in is the way back in."
    github_available = rows[SIGNIN_CONFIGURED].evidence["state"] == "on"
    assert (SIGNIN_ALLOWLIST in rows) is github_available
    if github_available:  # The database has no GitHub account.
        assert rows[SIGNIN_ALLOWLIST].state == "fail"
        assert "local sign-in" in rows[SIGNIN_ALLOWLIST].fix.text


@pytest.mark.asyncio
@pytest.mark.parametrize("has_session_factory", [False, True])
async def test_signin_allowlist_unreadable_is_unknown(check_database, has_session_factory):
    _, ctx = check_database
    ctx.settings = settings.model_copy(update=SIGNIN)
    if not has_session_factory:
        ctx.session_factory = None

    [result] = await run_checks(ctx, ids={SIGNIN_ALLOWLIST})

    assert result.state == "unknown"
    if not has_session_factory:
        assert result.summary == "The Synth City database is not available to this check"


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider_status", "payload", "state"), [
    (200, {"error": "device_flow_disabled"}, "fail"),
    (400, {"error": "device_flow_disabled"}, "fail"),
    (200, {"device_code": "fake-device-code", "user_code": "fake-user-code"}, "pass"),
    (200, {"error": "unrecognized-provider-error"}, "unknown"),
    (200, {"error": "unrecognized-provider-error", "device_code": "fake-device-code",
           "user_code": "fake-user-code"}, "unknown"),
    (200, {"device_code": ""}, "unknown"),
    (200, {"device_code": "fake-device-code"}, "unknown"),
    (200, {"user_code": "fake-user-code"}, "unknown"),
    (503, {"error": "device_flow_disabled"}, "unknown"),
    (None, {}, "unknown"),
])
async def test_device_flow_reports_provider_evidence(
    check_database, monkeypatch, caplog, provider_status, payload, state,
):
    _, ctx = check_database
    base_url = "https://oauth.example"
    ctx.settings = settings.model_copy(update={
        **SIGNIN, "github_device_flow_enabled": True, "github_oauth_base_url": base_url,
    })
    requests = []

    def handle(request):
        requests.append(request)
        if provider_status is None:
            raise httpx.ConnectError("fake unavailable", request=request)
        return httpx.Response(provider_status, json=payload)

    def client(url, config):
        assert url == base_url and config is ctx.settings
        return httpx.AsyncClient(base_url=url, transport=httpx.MockTransport(handle))

    monkeypatch.setattr(multi_user, "github_http_client", client)

    [result] = await run_checks(ctx, ids={SIGNIN_CONFIGURED})

    [request] = requests
    assert request.method == "POST"
    assert request.url.path == "/login/device/code"
    assert request.content == b"client_id=fake-oauth-client"
    assert result.state == state
    if state == "fail":
        assert "Enable Device Flow" in result.fix.text
    for value in ("fake-oauth-secret", "fake-device-code", "fake-user-code", "unrecognized-provider-error"):
        assert value not in result.model_dump_json() + caplog.text
