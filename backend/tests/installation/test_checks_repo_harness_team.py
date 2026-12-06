"""IH-2b checks against an in-memory database, temporary git repositories and a faked GitHub. No real GitHub,
tmux, harness login or agent home is read."""
import base64
import json
import subprocess
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models.base import Base
from app.models.database import AgentTeamPreset, AgentTeamSlot, TeamGithubScope
from app.services.github_client import GithubClient
from app.services.installation import engine
from app.services.installation.checks import git_github, harnesses, multi_user, scopes
from app.services.installation.layout import InstallationLayout, LayoutResult
from app.utils.path_utils import _scope_home, get_user_home

NOW = datetime(2026, 12, 6, tzinfo=UTC)


@pytest_asyncio.fixture
async def database():
    db_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with db_engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(db_engine, expire_on_commit=False)

    @asynccontextmanager
    async def factory():
        async with sessions() as session:
            yield session

    yield factory
    await db_engine.dispose()


def context(database, tmp_path, mode="quick_start"):
    layout = InstallationLayout(
        mode=mode, controller_user="controller", agent_user="agent", shared_group=None,
        install_root=tmp_path / "install", state_dir=tmp_path, work_root=tmp_path,
        controller_unit=None, tmux_unit=None, wsl=False,
    )
    return engine.CheckContext(LayoutResult(layout, "derived", None, []), settings, NOW, database, False)


async def team(database, *slots, autonomy=True, **scope_fields):
    """One preset with the given (provider, role, area_labels) slots and one enabled scope."""
    async with database() as session:
        preset = AgentTeamPreset(name="Team", created_by="test", autonomy_enabled=autonomy)
        session.add(preset)
        await session.flush()
        for position, (provider, role, labels) in enumerate(slots):
            session.add(AgentTeamSlot(preset_id=preset.id, position=position, display_name=f"S{position}",
                                      provider=provider, role=role, area_labels=labels, repo_id="repo",
                                      repo_path=str(Path.cwd()), repo_name="repo"))
        scope = TeamGithubScope(preset_id=preset.id, repo_owner="owner", repo_name="repo",
                                repo_path=scope_fields.pop("repo_path", "/absent"), enabled=True, **scope_fields)
        session.add(scope)
        await session.commit()
        return scope.id


def fake_github(monkeypatch, labels=()):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/labels"):
            return httpx.Response(200, json=[{"name": label} for label in labels])
        return httpx.Response(404, json={})
    http = httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(git_github, "github_client", lambda token: GithubClient(http=http, token="fake-token"))


def by_subject(results):
    return {row.subject: row for row in results}


def git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def checkout_with_workflow(path: Path, branches: list[str]) -> str:
    (path / ".github/workflows").mkdir(parents=True)
    (path / ".github/workflows/ci.yml").write_text(
        "on:\n  pull_request:\n    branches: " + json.dumps(branches) + "\njobs: {}\n", encoding="utf-8")
    git(path, "init", "-q", "-b", "main")
    git(path, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "add", ".")
    git(path, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "ci")
    git(path, "update-ref", "refs/remotes/origin/main", "HEAD")
    return str(path)


@pytest.mark.asyncio
async def test_ci_on_base_per_scope(database, tmp_path):
    passing = await team(database, base_ref="origin/main",
                         repo_path=checkout_with_workflow(tmp_path / "a", ["main", "release/**"]))
    failing = await team(database, base_ref="origin/main",
                         repo_path=checkout_with_workflow(tmp_path / "b", ["develop"]))

    rows = by_subject(await git_github._ci_on_base(context(database, tmp_path)))

    assert (rows[f"scope:{passing}"].state, rows[f"scope:{failing}"].state) == ("pass", "fail")
    assert rows[f"scope:{failing}"].evidence["branch"] == "main"


@pytest.mark.parametrize(("triggers", "branch", "runs"), [
    ({"pull_request": None}, "main", True),
    ({"pull_request": {"branches": ["release/*"]}}, "release/v4.5", True),
    ({"pull_request": {"branches": ["release/*"]}}, "release/v4/x", False),
    ({"pull_request": {"branches": ["**", "!main"]}}, "main", False),
    ({"pull_request_target": {"branches-ignore": ["main"]}}, "main", False),
    (["push", "pull_request"], "main", True),
    ({"push": {"branches": ["main"]}}, "main", False),
], ids=["any", "glob", "glob-one-segment", "negated", "ignored", "list", "push-only"])
def test_workflow_trigger_filters(triggers, branch, runs):
    assert git_github.workflow_runs_on_pull_requests_into({True: triggers}, branch) is runs


@pytest.mark.asyncio
async def test_scope_lane_labels_unmatched_fails(database, tmp_path, monkeypatch):
    fake_github(monkeypatch, labels=["frontend", "albiex-synth-city-ready"])
    scope_id = await team(database, ("codex-cli", "builder", ["backend"]), ("codex-cli", "builder", None))

    [row] = await scopes._lane_labels(context(database, tmp_path))

    assert (row.subject, row.state, row.evidence) == (f"scope:{scope_id}", "fail", {"unmatched": "S0: backend"})


@pytest.mark.asyncio
@pytest.mark.parametrize(("role", "required_checks", "state"), [
    ("builder", [{"name": "tests"}], "fail"),
    ("verifier", [], "fail"),
    ("verifier", [{"name": "tests"}], "pass"),
], ids=["no-verifier", "no-required-checks", "complete"])
async def test_auto_merge_requirements(database, tmp_path, role, required_checks, state):
    await team(database, ("codex-cli", role, None), merge_policy="auto",
               delivery_policy={"required_checks": required_checks})

    [row] = await scopes._auto_merge_requirements(context(database, tmp_path))

    assert row.state == state


def dedicated_agent(monkeypatch, home: Path):
    monkeypatch.setattr(harnesses.pwd, "getpwnam", lambda name: SimpleNamespace(pw_dir=str(home)))


@pytest.mark.asyncio
async def test_dedicated_harness_uses_agent_home_contextvar(database, tmp_path, monkeypatch):
    agent_home = tmp_path / "agent"
    (agent_home / ".claude").mkdir(parents=True)
    (agent_home / ".claude/.credentials.json").write_text("{}", encoding="utf-8")
    dedicated_agent(monkeypatch, agent_home)
    homes = []
    real_login_file = harnesses._login_file
    monkeypatch.setattr(harnesses, "_login_file", lambda provider: homes.append(get_user_home())
                        or real_login_file(provider))
    await team(database, ("claude-code", "builder", None), ("codex-cli", "builder", None))

    rows = by_subject(await harnesses._login(context(database, tmp_path, "dedicated")))

    assert homes == [agent_home] and _scope_home.get() is None
    assert rows["provider:claude-code"].state == "pass"
    codex = rows["provider:codex-cli"]
    assert (codex.state, codex.evidence) == ("unknown", {"reason": "agent home not readable through the scope context"})
    assert "issues/2101" in codex.fix.text


@pytest.mark.asyncio
async def test_dedicated_harness_binary_subresult_unknown(database, tmp_path, monkeypatch):
    dedicated_agent(monkeypatch, tmp_path)
    await team(database, ("claude-code", "builder", None))

    [row] = await harnesses._binary(context(database, tmp_path, "dedicated"))

    assert (row.state, row.evidence) == ("unknown", {"reason": "requires running as the agent user"})


@pytest.mark.asyncio
async def test_dedicated_unreadable_agent_home_unknown(database, tmp_path, monkeypatch):
    dedicated_agent(monkeypatch, tmp_path / "locked")
    monkeypatch.setattr(harnesses.os, "access", lambda path, mode: False)
    await team(database, ("claude-code", "builder", None))

    [row] = await harnesses._agent_mail(context(database, tmp_path, "dedicated"))

    assert (row.subject, row.state, row.evidence) == ("provider:claude-code", "unknown",
                                                      {"reason": "agent home not readable"})


def codex_login(home: Path, expires: datetime) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": int(expires.timestamp())}).encode()).decode().rstrip("=")
    token = f"header.{payload}.private-signature-value"
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text(json.dumps({"tokens": {"id_token": token}}), encoding="utf-8")
    return token


@pytest.mark.asyncio
@pytest.mark.parametrize(("days", "state"), [(-1, "fail"), (3, "warn"), (30, "pass")])
async def test_codex_login_expiry_without_token_value(database, tmp_path, monkeypatch, caplog, days, state):
    token = codex_login(tmp_path / "codex", NOW + timedelta(days=days))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    await team(database, ("codex-cli", "builder", None))

    [row] = await harnesses._codex_login_expiry(context(database, tmp_path))

    assert row.state == state
    assert row.evidence == {"expires_at": (NOW + timedelta(days=days)).date().isoformat()}
    assert token.split(".")[1] not in repr(row) + caplog.text


@pytest.mark.asyncio
async def test_multi_user_placeholders_unknown(tmp_path):
    rows = await engine._run_checks(context(None, tmp_path), multi_user.CHECKS)

    assert {row.id for row in rows} == {
        "users.first_admin", "users.every_team_has_director", "signin.configured", "signin.allowlist"}
    assert {(row.state, row.severity, row.summary) for row in rows} == {
        ("unknown", "recommended", "available after multi-user step 1/2")}
