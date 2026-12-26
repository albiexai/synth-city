"""#969: the global scope of a Harnesses page is a chosen OS user's home, not the controller's.

Single-user installs keep reading the controller's home. With harness_agent_user set, the default is the agent
user's home, the header can pick the controller instead, and no other user can be named. Every test builds two
real home trees and reads them through the API, so a fall-back to the controller's home shows as a wrong count.
"""
import json
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models.database  # noqa: F401
from app.config import settings
from app.database import Base
from app.main import app
from app.utils import path_utils
from tests.auth_clients import admin, anonymous, gated_app, member

AGENT = "agentuser"
HEADER = "X-Harness-Scope-User"


def _populate(home: Path, tag: str, *, skills=0, agents=0, commands=0, servers=0) -> None:
    claude = home / ".claude"
    for index in range(skills):
        skill = claude / "skills" / f"{tag}-skill-{index}"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"---\nname: {tag}-skill-{index}\ndescription: {tag} skill\n---\nBody\n")
    for index in range(agents):
        (claude / "agents").mkdir(parents=True, exist_ok=True)
        (claude / "agents" / f"{tag}-agent-{index}.md").write_text(
            f"---\nname: {tag}-agent-{index}\ndescription: {tag} agent\n---\nBody\n")
    for index in range(commands):
        (claude / "commands").mkdir(parents=True, exist_ok=True)
        (claude / "commands" / f"{tag}-command-{index}.md").write_text(f"---\ndescription: {tag}\n---\nBody\n")
    claude.mkdir(parents=True, exist_ok=True)
    (claude / "CLAUDE.md").write_text(f"# {tag} memory\n")
    (claude / "settings.json").write_text(json.dumps({
        "model": f"{tag}-model",
        "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": f"echo {tag}"}]}]},
    }))
    (home / ".claude.json").write_text(json.dumps({
        "mcpServers": {f"{tag}-server-{i}": {"command": "true"} for i in range(servers)}}))


def _make_homes(tmp_path, monkeypatch):
    controller, agent = tmp_path / "controller", tmp_path / "agent"
    controller.mkdir(), agent.mkdir()
    _populate(controller, "ctl")  # the controller has nothing: the page used to say "None yet"
    _populate(agent, "agt", skills=1, agents=2, commands=1, servers=3)
    monkeypatch.setenv("HOME", str(controller))
    monkeypatch.setattr(
        path_utils.pwd, "getpwnam",
        lambda name: SimpleNamespace(pw_dir=str(agent)) if name == AGENT else (_ for _ in ()).throw(KeyError(name)),
    )
    return SimpleNamespace(controller=controller, agent=agent)


@pytest.fixture
def homes(tmp_path, monkeypatch):
    return _make_homes(tmp_path, monkeypatch)


@pytest_asyncio.fixture
async def session_maker():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def admin_client(session_maker):
    """An admin: only an admin may read or change what is in a home."""
    with gated_app(session_maker) as gated:
        async with session_maker() as db, admin(gated, db) as caller:
            yield caller


client = admin_client  # who `client` is, here and where a test file imports it


@pytest_asyncio.fixture
async def member_client(session_maker):
    """A member: the provider list is the one page here that every signed-in person may read."""
    with gated_app(session_maker) as gated:
        async with session_maker() as db, member(gated, db) as caller:
            yield caller


async def _counts(client, headers=None) -> dict:
    api = "/api/v1"
    get = lambda url: client.get(api + url, headers=headers or {})  # noqa: E731
    skills, agents, commands, servers = (await get("/agents/skills"), await get("/agents"),
                                         await get("/commands"), await get("/mcp/servers"))
    for response in (skills, agents, commands, servers):
        assert response.status_code == 200, response.text
    return {
        "skills": len([s for s in skills.json()["skills"] if s["location"] == "user"]),
        "agents": len([a for a in agents.json()["agents"] if a["scope"] == "user"]),
        "commands": len([c for c in commands.json()["commands"] if c["scope"] == "user"]),
        "servers": len([s for s in servers.json()["servers"] if s["scope"] == "user"]),
    }


@pytest.mark.asyncio
async def test_a_single_user_install_reads_the_controllers_home_unchanged(homes, client):
    _populate(homes.controller, "ctl", skills=2, agents=1, commands=3, servers=1)
    assert settings.harness_agent_user is None
    assert await _counts(client) == {"skills": 2, "agents": 1, "commands": 3, "servers": 1}
    body = (await client.get("/api/v1/harness-scope")).json()
    assert [u["name"] for u in body["users"]] == [path_utils.controller_user_name()]
    assert body["default_user"] == path_utils.controller_user_name()
    assert body["users"][0]["claude_dir"] == str(homes.controller / ".claude")


@pytest.mark.asyncio
async def test_an_agent_user_is_the_default_global_scope_on_a_two_user_install(homes, client, monkeypatch):
    monkeypatch.setattr(settings, "harness_agent_user", AGENT)
    # Fails if the resolution falls back to the controller's home (which has 0 of each).
    assert await _counts(client) == {"skills": 1, "agents": 2, "commands": 1, "servers": 3}
    body = (await client.get("/api/v1/harness-scope")).json()
    assert body["default_user"] == AGENT
    by_name = {u["name"]: u for u in body["users"]}
    assert by_name[AGENT]["claude_dir"] == str(homes.agent / ".claude") and by_name[AGENT]["is_default"]
    assert by_name[path_utils.controller_user_name()]["claude_dir"] == str(homes.controller / ".claude")
    assert not by_name[path_utils.controller_user_name()]["is_default"]


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_the_header_switches_between_the_two_users_and_nothing_leaks_across_requests(homes, client, monkeypatch):
    monkeypatch.setattr(settings, "harness_agent_user", AGENT)
    controller = path_utils.controller_user_name()
    empty = {"skills": 0, "agents": 0, "commands": 0, "servers": 0}
    agent = {"skills": 1, "agents": 2, "commands": 1, "servers": 3}
    assert await _counts(client, {HEADER: controller}) == empty
    assert await _counts(client, {HEADER: AGENT}) == agent
    assert await _counts(client, {HEADER: controller}) == empty
    assert await _counts(client) == agent  # a request without the header never inherits the last one
    assert path_utils.get_user_home() == homes.controller  # and nothing outside a request sees the override


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_other_surfaces_follow_the_chosen_user(homes, client, monkeypatch):
    monkeypatch.setattr(settings, "harness_agent_user", AGENT)
    for user, tag in ((AGENT, "agt"), (path_utils.controller_user_name(), "ctl")):
        headers = {HEADER: user}
        hooks = (await client.get("/api/v1/hooks", headers=headers)).json()["hooks"]
        assert [h["command"] for h in hooks] == [f"echo {tag}"], user
        hierarchy = await client.get("/api/v1/memory/hierarchy", headers=headers)
        user_file = next(f for f in hierarchy.json()["files"] if f["scope"] == "user")
        assert user_file["path"] == str((homes.agent if tag == "agt" else homes.controller) / ".claude" / "CLAUDE.md"), user
        config = await client.get("/api/v1/config", headers=headers)
        assert f"{tag}-model" in json.dumps(config.json()), user


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_a_user_outside_the_allowed_list_is_refused(homes, client, monkeypatch):
    monkeypatch.setattr(settings, "harness_agent_user", AGENT)
    for name in ("root", "someone-else", "../agent", AGENT + " "):
        response = await client.get("/api/v1/agents/skills", headers={HEADER: name})
        assert response.status_code == 400, name
    # With no agent user configured the agent's name is not allowed either.
    monkeypatch.setattr(settings, "harness_agent_user", None)
    assert (await client.get("/api/v1/agents/skills", headers={HEADER: AGENT})).status_code == 400


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_a_configured_user_that_does_not_exist_is_an_error_not_a_fall_back(homes, client, monkeypatch):
    monkeypatch.setattr(settings, "harness_agent_user", "nobody-here")
    response = await client.get("/api/v1/agents/skills")
    assert response.status_code == 503 and "nobody-here" in response.json()["detail"]
    assert (await client.get("/api/v1/harness-scope")).status_code == 503


@pytest.mark.asyncio
async def test_the_agent_user_is_the_controller_user_when_they_are_the_same(homes, client, monkeypatch):
    monkeypatch.setattr(settings, "harness_agent_user", path_utils.controller_user_name())
    body = (await client.get("/api/v1/harness-scope")).json()
    assert len(body["users"]) == 1 and body["users"][0]["is_default"]


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_a_home_the_controller_cannot_write_answers_403_and_names_it(homes, client, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root can write everywhere")
    monkeypatch.setattr(settings, "harness_agent_user", AGENT)
    agents = homes.agent / ".claude" / "agents"
    agents.chmod(0o555)
    try:
        response = await client.post("/api/v1/agents", json={"name": "new", "scope": "user", "prompt": "Body"})
        assert response.status_code == 403, response.text
        assert str(agents) in response.json()["detail"] and AGENT in response.json()["detail"]
        # A read of the same home still works: only the write is refused.
        assert (await client.get("/api/v1/agents")).status_code == 200
    finally:
        agents.chmod(0o755)


@pytest.mark.asyncio
async def test_the_harness_scope_listing_reports_an_unwritable_claude_directory(homes, client, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root can write everywhere")
    monkeypatch.setattr(settings, "harness_agent_user", AGENT)
    claude = homes.agent / ".claude"
    claude.chmod(0o555)
    try:
        scope = {u["name"]: u for u in (await client.get("/api/v1/harness-scope")).json()["users"]}
        assert scope[AGENT]["readable"] is True and scope[AGENT]["writable"] is False
    finally:
        claude.chmod(0o755)


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_backups_and_the_controllers_own_data_never_follow_the_scope(homes, client, monkeypatch):
    from app.services.backup_service import get_backup_storage_dir

    monkeypatch.setattr(settings, "harness_agent_user", AGENT)
    token = path_utils.set_scope_home(homes.agent)
    try:
        assert get_backup_storage_dir() == homes.controller / ".albiex-synth-city" / "backups"
    finally:
        path_utils._scope_home.reset(token)


# --- #970 review: OAuth callback binding, MCP cache partition ---------------------------------------------

class _FakeTokenClient:
    """Stands in for the identity provider's token endpoint. No network is used."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, data=None, headers=None, json=None):
        return SimpleNamespace(
            status_code=200, text="",
            json=lambda: {"access_token": "synthetic-access", "refresh_token": "synthetic-refresh", "expires_in": 60},
        )


def _configure_oauth(homes, monkeypatch):
    from app.api.v1 import mcp as mcp_api
    from app.services import oauth_service as oauth_module

    for home in (homes.controller, homes.agent):
        (home / ".claude.json").write_text(json.dumps({"mcpServers": {"remote": {"type": "http", "url": "https://mcp.example.test/mcp"}}}))
    monkeypatch.setattr(settings, "harness_agent_user", AGENT)

    async def metadata(self, server_url):
        return {"authorization_endpoint": "https://idp.example.test/authorize",
                "token_endpoint": "https://idp.example.test/token",
                "registration_endpoint": "https://idp.example.test/register"}

    async def register(self, registration_endpoint, redirect_uri, server_name):
        return {"client_id": "synthetic-client"}

    monkeypatch.setattr(oauth_module.MCPOAuthService, "_discover_oauth_metadata", metadata)
    monkeypatch.setattr(oauth_module.MCPOAuthService, "_register_client", register)
    # Replace the name inside the service module only: the test client is an httpx.AsyncClient too.
    fake_httpx = SimpleNamespace(**{name: getattr(httpx, name) for name in dir(httpx) if not name.startswith("_")})
    fake_httpx.AsyncClient = _FakeTokenClient
    monkeypatch.setattr(oauth_module, "httpx", fake_httpx)
    monkeypatch.setattr(mcp_api.oauth_service, "_pending", {})


@pytest.fixture
def oauth_flow(homes, monkeypatch):
    _configure_oauth(homes, monkeypatch)
    return homes


@pytest.fixture
def fresh_oauth_flow(tmp_path_factory, monkeypatch):
    @contextmanager
    def open_flow():
        with monkeypatch.context() as patch:
            homes = _make_homes(tmp_path_factory.mktemp("oauth-flow"), patch)
            _configure_oauth(homes, patch)
            yield homes

    return open_flow


async def _start(client, user):
    response = await client.post("/api/v1/mcp/servers/remote/auth/start", headers={HEADER: user})
    assert response.status_code == 200, response.text
    return response.json()["state"]


def _credentials(home: Path) -> Path:
    return home / ".claude" / ".credentials.json"


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_the_oauth_token_goes_to_the_home_of_the_user_who_started_the_flow(fresh_oauth_flow, client):
    controller = path_utils.controller_user_name()
    for headers in ({}, {HEADER: AGENT}, {HEADER: controller}):
        with fresh_oauth_flow() as homes:
            state = await _start(client, controller)
            async with anonymous(app) as redirected:  # the identity provider sends the browser here with no sign-in
                response = await redirected.get(
                    "/api/v1/mcp/auth/callback", params={"code": "c", "state": state}, headers=headers,
                )
            assert response.status_code == 200, response.text
            assert _credentials(homes.controller).exists()
            assert not _credentials(homes.agent).exists()


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_a_flow_started_on_the_agent_page_writes_the_agent_home_even_from_a_controller_callback(oauth_flow, client):
    state = await _start(client, AGENT)

    async with anonymous(app) as redirected:
        response = await redirected.get(
            "/api/v1/mcp/auth/callback", params={"code": "c", "state": state},
            headers={HEADER: path_utils.controller_user_name()},
        )

    assert response.status_code == 200, response.text
    assert _credentials(oauth_flow.agent).exists() and not _credentials(oauth_flow.controller).exists()
    assert path_utils.get_user_home() == oauth_flow.controller  # the write left no override behind


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_the_mcp_cache_is_kept_apart_per_user_home(homes, client, session_maker, monkeypatch):
    monkeypatch.setattr(settings, "harness_agent_user", AGENT)
    controller = path_utils.controller_user_name()
    (homes.controller / ".claude.json").write_text(json.dumps({"mcpServers": {"same": {"command": "ctl-cmd"}}}))
    (homes.agent / ".claude.json").write_text(json.dumps({"mcpServers": {"same": {"command": "agt-cmd"}}}))
    from app.services.mcp_service import MCPService

    service = MCPService()
    async with session_maker() as db:
        token = path_utils.set_scope_home(homes.agent)
        try:
            await service.update_server_cache(
                "same", "user", {"success": True, "server_name": "agt-identity", "tools": [{"name": "agt-tool"}], "tool_count": 1},
                "hash-agt", db)
        finally:
            path_utils._scope_home.reset(token)

    seen = {}
    for user in (AGENT, controller, AGENT):
        servers = (await client.get("/api/v1/mcp/servers", headers={HEADER: user})).json()["servers"]
        same = next(s for s in servers if s["name"] == "same" and s["scope"] == "user")
        seen.setdefault(user, []).append((same["command"], same["mcp_server_name"], same["is_connected"], same["tool_count"]))

    # The agent user's observation belongs to the agent user's server only, before and after switching.
    assert seen[AGENT] == [("agt-cmd", "agt-identity", True, 1)] * 2
    assert seen[controller] == [("ctl-cmd", None, None, None)]  # never tested here: no observation of its own


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("scope,transport", [("user", "http"), ("project", "sse")])
async def test_mcp_masks_secrets_preserves_them_on_save_and_uses_them_for_connections(
    homes, client, monkeypatch, scope, transport,
):
    from app.services import mcp_service as mcp_module

    monkeypatch.setattr(settings, "harness_agent_user", AGENT)
    scope_header = {HEADER: AGENT}
    project = homes.agent / "fixture-project"
    project.mkdir()
    config_path = (homes.agent / ".claude.json") if scope == "user" else project / ".mcp.json"
    url = "https://mcp.example.test/mcp"
    secret_headers = {
        "Authorization": "Bearer fixture-auth",
        "COOKIE": "fixture-cookie",
        "X-Api-Key": "fixture-key",
        "X-Session-Token": "fixture-token",
        "X-Client-Secret": "fixture-secret",
        "X-Password": "fixture-password",
    }
    headers = {**secret_headers, "X-Trace": "fixture-trace"}
    env = {"TOKEN": "fixture-env-token", "MODE": "fixture-mode"}
    config_path.write_text(json.dumps({"mcpServers": {"remote": {
        "type": transport, "url": url, "headers": headers, "env": env,
    }}}))

    collection = "/api/v1/mcp/servers"
    detail = f"{collection}/remote"
    project_param = {"project_path": str(project)} if scope == "project" else {}
    params = {"scope": scope, **project_param}
    masked = "***MASKED***"
    expected_headers = {**dict.fromkeys(secret_headers, masked), "X-Trace": headers["X-Trace"]}
    expected_env = {"TOKEN": masked, "MODE": env["MODE"]}

    listed = await client.get(collection, params=project_param, headers=scope_header)
    assert listed.status_code == 200
    entry = next(server for server in listed.json()["servers"] if server["name"] == "remote" and server["scope"] == scope)
    single = await client.get(detail, params=params, headers=scope_header)
    assert single.status_code == 200
    for server in (entry, single.json()):
        assert server["headers"] == expected_headers
        assert server["env"] == expected_env

    saved_headers = {key.lower(): value for key, value in entry["headers"].items()}
    update = await client.put(detail, params=params, headers=scope_header,
                              json={"headers": saved_headers, "env": entry["env"]})
    assert update.status_code == 200
    assert update.json()["headers"] == saved_headers and update.json()["env"] == expected_env
    raw = json.loads(config_path.read_text())["mcpServers"]["remote"]
    assert raw["headers"] == {key.lower(): value for key, value in headers.items()}
    assert raw["env"] == env

    requests = []

    def receive(request):
        requests.append(request)
        if transport == "sse":
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"})
        return httpx.Response(200, json={})

    monkeypatch.setattr(mcp_module, "httpx", SimpleNamespace(
        AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(receive), **kwargs),
        TimeoutException=httpx.TimeoutException, RequestError=httpx.RequestError,
    ))
    monkeypatch.setattr(mcp_module.CredentialsService, "get_mcp_token", lambda *_: None)
    connected = await client.post(f"{detail}/test", params=params, headers=scope_header)
    assert connected.status_code == 200 and connected.json()["success"]
    request, = requests
    assert str(request.url) == url
    assert {key: request.headers[key] for key in headers} == headers

    cleared = await client.put(detail, params=params, headers=scope_header,
                               json={"headers": {}, "env": {"TOKEN": "fixture-rotated"}})
    assert cleared.status_code == 200
    raw = json.loads(config_path.read_text())["mcpServers"]["remote"]
    assert raw["headers"] == {} and raw["env"] == {"TOKEN": "fixture-rotated"}


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_mcp_project_user_entry_keeps_its_origin_and_exact_header_variants(homes, client, monkeypatch):
    from app.services import mcp_service as mcp_module

    monkeypatch.setattr(settings, "harness_agent_user", AGENT)
    scope_header = {HEADER: AGENT}
    project = str(homes.agent / "fixture-project")
    config_path = homes.agent / ".claude.json"
    global_entry = {"type": "http", "url": "https://global.example.test/mcp",
                    "headers": {"Authorization": "Bearer fixture-global"}}
    project_headers = {"Authorization": "Bearer fixture-first", "authorization": "Bearer fixture-second"}
    project_entry = {"type": "http", "url": "https://project.example.test/mcp", "headers": project_headers}
    config_path.write_text(json.dumps({
        "mcpServers": {"same": global_entry},
        "projects": {project: {"mcpServers": {"same": project_entry}}},
    }))

    collection = "/api/v1/mcp/servers"
    detail = f"{collection}/same"
    params = {"scope": "user", "project_path": project}
    listed = await client.get(collection, params={"project_path": project}, headers=scope_header)
    single = await client.get(detail, params=params, headers=scope_header)
    assert listed.status_code == single.status_code == 200
    entry, = [server for server in listed.json()["servers"] if server["name"] == "same" and server["scope"] == "user"]
    assert entry["source"] == single.json()["source"] == "project"
    assert entry["url"] == single.json()["url"] == project_entry["url"]
    masked_headers = dict.fromkeys(project_headers, "***MASKED***")
    assert entry["headers"] == single.json()["headers"] == masked_headers

    save_params = {**params, "config_origin": entry["source"]}
    updated_url = "https://project.example.test/updated"
    saved = await client.put(detail, params=save_params, headers=scope_header,
                             json={"headers": masked_headers, "url": updated_url})
    assert saved.status_code == 200 and saved.json()["headers"] == masked_headers
    persisted = config_path.read_text()
    raw = json.loads(persisted)
    assert raw["mcpServers"]["same"] == global_entry
    assert raw["projects"][project]["mcpServers"]["same"] == {**project_entry, "url": updated_url}

    ambiguous = await client.put(detail, params=save_params, headers=scope_header,
                                 json={"headers": {"AUTHORIZATION": "***MASKED***"}})
    assert (ambiguous.status_code, ambiguous.json()["detail"]) == (409, "ambiguous_mcp_header")
    changed = await client.put(detail, params={**save_params, "project_path": f"{project}-other"},
                               headers=scope_header, json={"url": updated_url})
    assert (changed.status_code, changed.json()["detail"]) == (409, "mcp_server_origin_changed")
    assert config_path.read_text() == persisted

    requests = []

    def receive(request):
        requests.append(request)
        return httpx.Response(200, json={})

    monkeypatch.setattr(mcp_module, "httpx", SimpleNamespace(
        AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(receive), **kwargs),
        TimeoutException=httpx.TimeoutException, RequestError=httpx.RequestError,
    ))
    monkeypatch.setattr(mcp_module.CredentialsService, "get_mcp_token", lambda *_: None)
    connected = await client.post(f"{detail}/test", params=params, headers=scope_header)
    assert connected.status_code == 200 and connected.json()["success"]
    request, = requests
    assert str(request.url) == updated_url
    assert request.headers.get_list("authorization") == list(project_headers.values())


@pytest.mark.asyncio
@pytest.mark.parametrize(("scope", "origin", "removed"), [
    ("user", "global", "global"),
    ("user", "project", "local"),
    ("local", None, "local"),
    ("project", "project", "project"),
])
async def test_mcp_delete_changes_only_the_named_origin(homes, client, monkeypatch, scope, origin, removed):
    monkeypatch.setattr(settings, "harness_agent_user", AGENT)
    project = homes.agent / "delete-fixture"
    project.mkdir()
    user_config = homes.agent / ".claude.json"
    project_config = project / ".mcp.json"
    global_entry = {"command": "global-tool"}
    local_entry = {"command": "local-tool"}
    project_entry = {"command": "project-tool"}
    user_document = {
        "mcpServers": {"same": global_entry, "keep": {"command": "keep-tool"}},
        "projects": {str(project): {"mcpServers": {"same": local_entry}, "allowedTools": []}},
    }
    project_document = {"mcpServers": {"same": project_entry}}
    user_config.write_text(json.dumps(user_document))
    project_config.write_text(json.dumps(project_document))
    params = {"scope": scope, "project_path": str(project)}
    if origin is not None:
        params["config_origin"] = origin
    request = {"params": params, "headers": {HEADER: AGENT}}

    deleted = await client.delete("/api/v1/mcp/servers/same", **request)
    assert deleted.status_code == 204
    missing = await client.delete("/api/v1/mcp/servers/same", **request)
    assert missing.status_code == 404

    expected_maps = {
        "global": user_document["mcpServers"],
        "local": user_document["projects"][str(project)]["mcpServers"],
        "project": project_document["mcpServers"],
    }
    del expected_maps[removed]["same"]
    assert json.loads(user_config.read_text()) == user_document
    assert json.loads(project_config.read_text()) == project_document


@pytest.mark.asyncio
@pytest.mark.parametrize("with_project_path", [False, True])
async def test_mcp_delete_refuses_ambiguous_user_origin(homes, client, monkeypatch, with_project_path):
    monkeypatch.setattr(settings, "harness_agent_user", AGENT)
    project = str(homes.agent / "delete-fixture")
    config = homes.agent / ".claude.json"
    persisted = json.dumps({
        "mcpServers": {"same": {"command": "global-tool"}},
        "projects": {project: {"mcpServers": {"same": {"command": "local-tool"}}}},
    })
    config.write_text(persisted)
    params = {"scope": "user"}
    if with_project_path:
        params["project_path"] = project

    refused = await client.delete("/api/v1/mcp/servers/same", params=params, headers={HEADER: AGENT})

    assert refused.status_code == 409
    assert "config_origin" in refused.json()["detail"]
    assert config.read_text() == persisted


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_the_controllers_own_cache_key_is_unchanged(homes):
    from app.services.mcp_service import MCPService

    assert MCPService._cache_scope("user") == "user"  # a single-user install keeps its existing cache
    assert MCPService._cache_scope("project") == "project"
    token = path_utils.set_scope_home(homes.agent)
    try:
        assert MCPService._cache_scope("user") == f"user:{homes.agent}"
        assert MCPService._cache_scope("project") == "project"
    finally:
        path_utils._scope_home.reset(token)


# --- #970 backend gate: importing path_utils must stay cheap ----------------------------------------------

def test_importing_path_utils_does_not_import_the_settings_stack():
    """provider_operations_service imports path_utils through the Claude Code provider, and a readiness test starts
    that import in a fresh Python inside a 0.7 second window. The settings are read when a scope is resolved, not
    when the module loads, so the import costs what it cost before #969 (a hosted backend check failed on 645b0c56
    and 9c25a0d8; the cause there is unconfirmed, and this guard only keeps the measured import cost from returning).
    """
    import subprocess
    import sys

    import app

    backend = Path(app.__file__).resolve().parent.parent
    result = subprocess.run(
        [sys.executable, "-c",
         "import sys, app.utils.path_utils; "
         "loaded = [m for m in ('app.config', 'pydantic_settings') if m in sys.modules]; "
         "print(','.join(loaded)); sys.exit(1 if loaded else 0)"],
        cwd=backend, capture_output=True, text=True, timeout=60,
    )

    assert result.returncode == 0, f"importing path_utils loaded: {result.stdout.strip()} {result.stderr[-300:]}"

@pytest.mark.parametrize(("module", "helper", "variable", "relative"), [
    ("codex_cli", "get_codex_home", "CODEX_HOME", ".codex"),
    ("copilot_cli", "get_copilot_home", "COPILOT_HOME", ".copilot"),
    ("opencode_cli", "get_opencode_home", "OPENCODE_CONFIG_DIR", ".config/opencode"),
    ("muse_cli", "muse_config_dir", "MUSE_CONFIG_DIR", ".config/muse"),
    ("antigravity_cli", "antigravity_home", None, ".gemini"),
])
def test_provider_homes_follow_the_scoped_user(tmp_path, monkeypatch, module, helper, variable, relative):
    """#2101: another user's scoped home wins over the controller's own environment; the controller's own scope and
    no scope change nothing."""
    import importlib
    home_of = getattr(importlib.import_module(f"app.services.providers.{module}"), helper)
    monkeypatch.setenv("HOME", str(tmp_path / "controller"))
    if variable:
        monkeypatch.setenv(variable, str(tmp_path / "override"))
    unscoped = home_of()
    assert unscoped == (tmp_path / "override" if variable else tmp_path / "controller" / relative)

    for scope, expected in ((tmp_path / "controller", unscoped),          # the controller's own scope keeps its setting
                            (tmp_path / "agent", tmp_path / "agent" / relative)):
        token = path_utils.set_scope_home(scope)
        try:
            assert home_of() == expected
        finally:
            path_utils._scope_home.reset(token)
    assert home_of() == unscoped  # the scope ends with its caller
