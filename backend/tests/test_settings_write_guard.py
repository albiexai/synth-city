"""Settings writes need a sign-in or the emergency key.

These routers change the controller's own harness settings. Several of those
settings are commands that run (hooks, MCP servers, the status line), so a
write is as strong as running a command as the controller. Every write on them
is really sent here, with no credential and with a wrong emergency key.
"""
import importlib
import re

import pytest
import pytest_asyncio
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.database import Base
from tests.auth_clients import anonymous, emergency_key, gated_app

pytestmark = pytest.mark.invariant

READ_METHODS = {"GET", "HEAD", "OPTIONS"}
GUARDED_MODULES = [
    "agents", "backup", "cli", "codex_config", "commands", "config", "hooks", "mcp",
    "memory", "output_styles", "permissions", "plugins", "projects", "providers",
    "statusline", "usage",
]
# Prefixes given to include_router in app/api/v1/router.py.
INCLUDE_PREFIXES = {"mcp": "/mcp"}


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


def _routes(write: bool) -> list[tuple[str, str]]:
    """Read each module's own router: FastAPI 0.143 no longer flattens app.routes."""
    found = []
    for name in GUARDED_MODULES:
        module = importlib.import_module(f"app.api.v1.{name}")
        prefix = settings.api_v1_prefix + INCLUDE_PREFIXES.get(name, "")
        for route in module.router.routes:
            if not isinstance(route, APIRoute):
                continue
            for method in sorted(route.methods):
                if (method not in READ_METHODS) == write:
                    found.append((method, _concrete(prefix + route.path)))
    return found


# Agent Mail install routes write the same native settings (hooks, MCP servers)
# but live on the Mail router, whose other writes must stay open to agents.
MAIL_INSTALL_WRITES = [
    ("POST", f"{settings.api_v1_prefix}/agent-mail/install/{harness}/{action}")
    for harness in ("claude-code", "codex", "copilot", "opencode", "muse", "antigravity")
    for action in ("apply", "uninstall")
]
WRITES = _routes(write=True) + MAIL_INSTALL_WRITES


@pytest_asyncio.fixture
async def gated(tmp_path, monkeypatch):
    # A guard check must not read the developer's installed MCP servers.
    monkeypatch.setenv("HOME", str(tmp_path))
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    try:
        with gated_app(sessions) as app:
            yield app
    finally:
        await engine.dispose()


def test_the_guarded_routers_have_writes():
    assert len(WRITES) > 50, WRITES
    assert ("POST", "/api/v1/mcp/servers/x/test") in WRITES
    assert ("POST", "/api/v1/hooks") in WRITES


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers,detail",
    [
        pytest.param(None, "signin_required", id="missing"),
        pytest.param({"X-Synth-City-Operator-Token": "wrong"}, "operator_token_invalid", id="invalid"),
    ],
)
async def test_a_write_without_the_key_is_refused(gated, headers, detail):
    async with emergency_key(gated), anonymous(gated) as nobody:  # a key is set, and this caller does not have it
        for method, path in WRITES:
            response = await nobody.request(method, path, headers=headers)

            assert (response.status_code, response.json()["detail"]) == (401, detail), (method, path)


@pytest.mark.asyncio
async def test_a_write_with_the_key_reaches_the_route(gated):
    async with emergency_key(gated) as holder:
        response = await holder.post("/api/v1/config/validate-settings", json={"settings": {}})

    assert response.status_code == 200, response.text
