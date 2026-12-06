"""Pin single-user behavior before switching the Step 1 authority guards."""

import asyncio
import os
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.invariant

_FAKE_KEY = "single-user-baseline-fake-key"
_FAKE_MAIL_TOKEN = "single-user-baseline-fake-mail-token"
_OPERATOR_HEADER = "X-Synth-City-Operator-Token"
_BASE = "/api/v1"


@dataclass(frozen=True)
class Outcome:
    status: int
    detail: str | None = None
    audit: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class RequestCase:
    method: str
    path: str
    body: dict | None
    expected: tuple[Outcome, Outcome, Outcome, Outcome]


_MISSING = Outcome(401, "operator_token_required")
_WRONG = Outcome(401, "operator_token_invalid")
_UNCONFIGURED = Outcome(503, "operator_token_unconfigured")
_SESSION_REQUIRED = Outcome(401, "session_token_required")
_OK = Outcome(200)
_CREDENTIAL_CASES = {
    "valid-key": (0, _FAKE_KEY, _FAKE_KEY),
    "missing-key": (1, _FAKE_KEY, None),
    "wrong-key": (2, _FAKE_KEY, "single-user-baseline-wrong-key"),
    "no-key-configured": (3, "", None),
}


def _requests(preset_id: int, config_file: Path, new_team: str) -> tuple[RequestCase, ...]:
    # This fixed list is safe to run on a database copy. These handlers either
    # stay on the test database and temporary HOME, or refuse before doing work.
    config_query = urlencode({"path": config_file})
    return (
        RequestCase("GET", "/cc-bridge/token?target=__baseline_no_pane__&purpose=interactive", None,
                    (_OK, _MISSING, _WRONG, _UNCONFIGURED)),
        RequestCase("PATCH", "/agent-mail/sessions/-1/wake-participation",
                    {"wake_enabled": False, "reason": "baseline_probe"},
                    (Outcome(404, "session_not_found"), _MISSING, _WRONG, _UNCONFIGURED)),
        RequestCase("POST", "/agent-teams/github-work-items/-1/abandon", {"reason": "single-user baseline"},
                    (Outcome(404, "GitHub work item not found"), _MISSING, _WRONG, _UNCONFIGURED)),
        RequestCase("PUT", f"/agent-teams/presets/{preset_id}/dispatch-pause",
                    {"paused": True, "reason": "single-user baseline"},
                    (Outcome(200, audit=(("operator", "api"),)), _MISSING, _WRONG, _UNCONFIGURED)),
        RequestCase("POST", f"/agent-teams/{preset_id}/campaign", {"selector": "baseline"},
                    (Outcome(400, "director_confirmation_required"), _MISSING, _WRONG, _UNCONFIGURED)),
        RequestCase("POST", "/agent-teams/presets", {"name": new_team},
                    (_OK, _MISSING, _WRONG, _UNCONFIGURED)),
        RequestCase("POST", "/agent-mail/messages/-1/ack", None, (_SESSION_REQUIRED,) * 4),
        RequestCase("POST", "/agent-teams/github-work-items/-1/retry", None,
                    (Outcome(404, "GitHub work item not found"), _MISSING, _WRONG, _UNCONFIGURED)),
        RequestCase("POST", "/config/validate-settings", {"settings": {}},
                    (_OK, _MISSING, _WRONG, _OK)),
        RequestCase("GET", f"/codex-config/raw?{config_query}", None,
                    (_OK, _MISSING, _WRONG, _OK)),
        RequestCase("PATCH", "/agent-mail/members/-1", {},
                    (Outcome(404, "Member not found"), _MISSING, _WRONG, Outcome(404, "Member not found"))),
        RequestCase("POST", "/agent-mail/hooks/session-end", {}, (_OK,) * 4),
    )


def _unexpected_external_effect(*_args, **_kwargs):
    pytest.fail("Single-user baseline attempted a subprocess or an outbound HTTP request")


@contextmanager
def _forbid_external_effects():
    # ASGITransport is in-process. Block actual sockets through HTTPX and any
    # application subprocess, including helpers that would call git or tmux.
    with (
        patch.object(subprocess, "Popen", _unexpected_external_effect),
        patch.object(httpx.HTTPTransport, "handle_request", _unexpected_external_effect),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _unexpected_external_effect),
    ):
        yield


async def _check_operator_key(mode: tuple[int, str, str | None], engine: AsyncEngine, home: Path):
    from app.config import settings
    from app.database import get_db
    from app.main import app
    from app.models.database import AgentTeamPreset, FactoryAuditEvent, MailAgentSession, MailTeamMember
    from app.services.agent_mail_service import agent_mail_service

    index, configured_key, provided_key = mode
    baseline_id = uuid4().hex
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    codex_home = home / "codex"
    codex_home.mkdir(exist_ok=True)
    config_file = codex_home / "config.toml"
    config_file.write_text('model = "fixture"\n', encoding="utf-8")

    async def isolated_db():
        async with sessions() as session:
            yield session

    async with sessions() as db:
        preset = AgentTeamPreset(name=f"Baseline fixture {baseline_id}")
        member = MailTeamMember(
            identity_key=f"baseline:{baseline_id}", display_name="Baseline fixture agent",
            repo_path=str(home), repo_name="baseline", repo_id=f"baseline:{baseline_id}",
        )
        db.add_all((preset, member))
        await db.flush()
        preset_id = preset.id
        mail_token = f"{_FAKE_MAIL_TOKEN}-{baseline_id}"
        db.add(MailAgentSession(
            member_id=member.id, source="mcp", session_key=f"baseline:{baseline_id}",
            capability_token_hash=agent_mail_service.hash_capability_token(mail_token),
        ))
        await db.commit()

    async def assert_result(client, method, path, body, headers, expected):
        async with sessions() as db:
            last_event = await db.scalar(select(func.max(FactoryAuditEvent.id))) or 0
        response = await client.request(method, _BASE + path, json=body, headers=headers)
        detail = response.json().get("detail")
        if isinstance(detail, dict):
            detail = detail.get("code")
        assert (response.status_code, detail) == (expected.status, expected.detail), (method, path)
        async with sessions() as db:
            rows = await db.execute(
                select(FactoryAuditEvent.actor_kind, FactoryAuditEvent.via)
                .where(FactoryAuditEvent.id > last_event)
                .order_by(FactoryAuditEvent.id)
            )
            assert tuple(tuple(row) for row in rows) == expected.audit, (method, path)

    headers = {_OPERATOR_HEADER: provided_key} if provided_key is not None else {}
    with (
        patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}),
        patch.object(settings, "operator_token", configured_key),
        patch.object(settings, "mail_capability_tokens_required", True),
        patch.dict(app.dependency_overrides, {get_db: isolated_db}),
        _forbid_external_effects(),
    ):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            for case in _requests(preset_id, config_file, f"Baseline create {baseline_id}"):
                await assert_result(client, case.method, case.path, case.body, headers, case.expected[index])

            # The existing Director guard refuses Mail before key and confirmation.
            # Plain operator and settings routes intentionally have no Mail case.
            mail_headers = {**headers, "X-Synth-City-Session-Token": mail_token}
            actor = "operator" if index == 0 else "member"
            await assert_result(
                client, "POST", f"/agent-teams/{preset_id}/campaign", {"selector": "baseline"}, mail_headers,
                Outcome(403, "director_action_not_via_mail", ((actor, "mail_tool"),)),
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _CREDENTIAL_CASES)
async def test_operator_key_results_unchanged(mode, tmp_path):
    from app.database import Base
    from app.main import app  # noqa: F401 - load all API models before creating the fixture schema

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'fixture.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await _check_operator_key(_CREDENTIAL_CASES[mode], engine, tmp_path)
    finally:
        await engine.dispose()


def test_on_database_copy(tmp_path):
    source = os.environ.get("SINGLE_USER_BASELINE_DB")
    if not source:
        pytest.skip("Set SINGLE_USER_BASELINE_DB to a SQLite backup on an isolated instance")
    source_uri = Path(source).resolve(strict=True).as_uri() + "?mode=ro"
    with TemporaryDirectory(dir=tmp_path) as directory:
        baseline_home = Path(directory)
        database = baseline_home / "baseline.db"
        with closing(sqlite3.connect(source_uri, uri=True)) as original, closing(sqlite3.connect(database)) as copy:
            original.backup(copy)
        result = subprocess.run(
            [sys.executable, "-m", "tests.users.test_single_user_unchanged"],
            cwd=baseline_home,
            env={
                "HOME": str(baseline_home),
                "DATABASE_URL": f"sqlite+aiosqlite:///{database}",
                "TEST_INSTANCE": "true",
                "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            capture_output=True,
            text=True,
            timeout=90,
        )
        if result.returncode:
            # A real database backup can contain private values. Report the
            # fixed credential-case label without exposing raw child output.
            labels = {f"Baseline assertion failed for {mode}." for mode in _CREDENTIAL_CASES}
            diagnostic = next((line for line in result.stderr.splitlines() if line in labels), None)
            pytest.fail(diagnostic or f"SQLite-copy baseline exited with status {result.returncode}.", pytrace=False)


async def _run_copied_baseline():
    # The parent supplies DATABASE_URL before this process imports app.database.
    baseline_home = Path.home()
    database = baseline_home / "baseline.db"
    if (
        Path.cwd() != baseline_home
        or os.environ.get("TEST_INSTANCE") != "true"
        or os.environ.get("DATABASE_URL") != f"sqlite+aiosqlite:///{database}"
        or not database.is_file()
    ):
        raise RuntimeError("Run the database-copy baseline through test_on_database_copy")
    with _forbid_external_effects():
        from app.database import engine, init_db

        try:
            await init_db()
            for mode, credential_case in _CREDENTIAL_CASES.items():
                try:
                    await _check_operator_key(credential_case, engine, baseline_home)
                except (AssertionError, pytest.fail.Exception):
                    print(f"Baseline assertion failed for {mode}.", file=sys.stderr)
                    raise
        finally:
            await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_run_copied_baseline())
