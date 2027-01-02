"""IH-2b checks against an in-memory database, temporary git repositories and a faked GitHub. No real GitHub,
tmux, harness login or agent home is read."""
import asyncio
import base64
import json
import os
import subprocess
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
import yaml
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models.base import Base
from app.models.database import AgentTeamPreset, AgentTeamSlot, SupervisorSession, TeamGithubScope
from app.services.github_client import GithubClient
from app.services.installation import engine
from app.services.installation.checks import git_github, harnesses, multi_user, scopes
from app.services.provider_readiness_service import ANTIGRAVITY_UNPROVEN_GATES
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
            session.add(AgentTeamSlot(preset_id=preset.id, position=position, display_name="Member",
                                      provider=provider, role=role, area_labels=labels, repo_id="repo",
                                      repo_path=str(Path.cwd()), repo_name="repo"))
        scope = TeamGithubScope(preset_id=preset.id, repo_owner="owner", repo_name="repo",
                                repo_path=scope_fields.pop("repo_path", "/absent"), enabled=True, **scope_fields)
        session.add(scope)
        await session.commit()
        return scope.id


def fake_github(monkeypatch, labels=(), repository=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/labels"):
            return httpx.Response(200, json=[{"name": label} for label in labels])
        if request.url.path == "/repos/owner/repo" and repository is not None:
            return httpx.Response(200, json=repository)
        return httpx.Response(404, json={})
    http = httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(git_github, "github_client", lambda token: GithubClient(http=http, token="fake-token"))


def by_subject(results):
    return {row.subject: row for row in results}


def git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def checkout_with_workflow(path: Path, branches: list[str] | str | None, branch="main") -> str:
    (path / ".github/workflows").mkdir(parents=True)
    (path / ("README" if branches is None else ".github/workflows/ci.yml")).write_text(
        "on:\n  pull_request:\n    branches: " + json.dumps(branches) + "\njobs: {}\n", encoding="utf-8")
    git(path, "init", "-q", "-b", "main")
    git(path, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "add", ".")
    git(path, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "ci")
    git(path, "update-ref", f"refs/remotes/origin/{branch}", "HEAD")
    return str(path)


@pytest.mark.asyncio
async def test_ci_on_base_per_scope(database, tmp_path):
    passing = await team(database, base_ref="origin/main",
                         repo_path=checkout_with_workflow(tmp_path / "a", ["main", "release/**"]))
    branch = "release/v4+hotfix"
    failing = await team(database, base_ref=f"origin/{branch}",
                         repo_path=checkout_with_workflow(tmp_path / "b", ["develop"], branch))
    no_workflows = await team(database, base_ref="origin/main", repo_path=checkout_with_workflow(tmp_path / "c", None))
    no_checkout = await team(database, base_ref="origin/main")
    scalar = await team(database, base_ref="origin/main", repo_path=checkout_with_workflow(tmp_path / "d", "main"))

    rows = by_subject(await git_github._ci_on_base(context(database, tmp_path)))

    assert [rows[f"scope:{scope}"].state for scope in (passing, failing, no_workflows, no_checkout, scalar)] == [
        "pass", "fail", "fail", "unknown", "pass"]
    assert rows[f"scope:{failing}"].evidence["branch"] == branch
    fix = rows[f"scope:{failing}"].fix
    assert fix.kind == "command"
    assert fix.text.splitlines()[:3] == ["on:", "  pull_request:", "    branches:"]
    trigger = yaml.safe_load(fix.text)
    assert git_github.workflow_runs_on_pull_requests_into(trigger, branch) is True
    assert git_github.workflow_runs_on_pull_requests_into(trigger, "release/v44hotfix") is False


@pytest.mark.parametrize(("triggers", "branch", "runs"), [
    ({"pull_request": None}, "main", True),
    ({"pull_request": {"branches": ["release/*"]}}, "release/v4.5", True),
    ({"pull_request": {"branches": ["release/*"]}}, "release/v4/x", False),
    ({"pull_request": {"branches": ["**", "!main"]}}, "main", False),
    ({"pull_request_target": {"branches-ignore": ["main"]}}, "main", False),
    (["push", "pull_request"], "main", True),
    ({"push": {"branches": ["main"]}}, "main", False),
    ({"pull_request": {"branches-ignore": ["release/[0-9]"]}}, "release/1", False),
    ({"pull_request": {"branches": ["v[0-9]+", "rc1?"]}}, "v10", True),
    ({"pull_request": {"branches": ["v[0-9]+", "rc1?"]}}, "rc", True),
    ({"pull_request": {"branches": ["release/[x"]}}, "release/x", None),
    ({"pull_request": {"types": ["closed"]}}, "main", False),
    ({"pull_request_target": {"types": "labeled"}}, "main", False),
    ({"pull_request": {"types": ["labeled", "opened"]}}, "main", True),
    ({"pull_request": {"types": {"opened": None}}}, "main", None),
    ({"pull_request": {"paths": ["docs/**"]}}, "main", None),
    ({"pull_request": {"paths-ignore": ["docs/**"]}}, "main", None),
    ({"pull_request": {"branches": ["develop"], "paths": ["docs/**"]}}, "main", False),
    ({"pull_request": {"branches-ignore": "main"}}, "main", False),
    ({"pull_request": {"branches": "main"}}, "main", True),
    ({"pull_request": {"branches": {"main": None}}}, "main", None),
    ({"pull_request": {"branches-ignore": [{"branch": "main"}]}}, "main", None),
    ({"pull_request": {"branches": ["main", {"branch": "other"}]}}, "main", None),
    ({"pull_request": {"branches-ignore": ""}}, "main", None),
    ({"pull_request": {"branches-ignore": ["main", ""]}}, "main", None),
], ids=["any", "glob", "glob-one-segment", "negated", "ignored", "list", "push-only", "class-ignored", "plus",
        "optional", "undecidable", "closed-only", "labeled-only", "opened", "types-mapping", "paths", "paths-ignore",
        "paths-on-excluded-branch", "scalar-ignore", "scalar-branch", "branches-mapping",
        "ignore-mapping-entry", "mixed-list", "empty-ignore", "empty-ignore-entry"])
def test_workflow_trigger_filters(triggers, branch, runs):
    assert git_github.workflow_runs_on_pull_requests_into({True: triggers}, branch) is runs


UNKNOWN_OWNER = "The factory cannot know whose these labels are."
MANY_READY = [f"team-{number:02}-ready" for number in range(12)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("others", "hint"), [
    (["already-done", "readying", "bug"], {}),
    (["Ready for B", "lane_ready", "already-done"],
     {"other_ready_looking_labels": "lane_ready, Ready for B", "note": UNKNOWN_OWNER}),
    (MANY_READY, {"other_ready_looking_labels": ", ".join(MANY_READY[:10]), "omitted_labels": "2", "note": UNKNOWN_OWNER}),
], ids=["none", "some", "more-than-ten"])
async def test_ready_label_pass_lists_other_ready_looking_labels(database, tmp_path, monkeypatch, others, hint):
    fake_github(monkeypatch, labels=["Albiex-Synth-City-Ready", *others])  # the own label, in other letters
    scope_id = await team(database)

    [row] = await scopes._ready_label(context(database, tmp_path))

    assert (row.subject, row.state, row.fix) == (f"scope:{scope_id}", "pass", None)
    assert row.evidence == {"label": "albiex-synth-city-ready", **hint}


@pytest.mark.asyncio
async def test_scope_lane_labels_unmatched_fails(database, tmp_path, monkeypatch):
    fake_github(monkeypatch, labels=["frontend", "albiex-synth-city-ready"])
    scope_id = await team(database, ("codex-cli", "builder", ["backend"]), ("codex-cli", "builder", ["frontend"]),
                          ("codex-cli", "coordinator", ["absent"]))  # same display names; a coordinator never builds

    [row] = await scopes._lane_labels(context(database, tmp_path))

    assert (row.subject, row.state, row.evidence) == (f"scope:{scope_id}", "fail", {"unmatched": "slot 1: backend"})


@pytest.mark.asyncio
@pytest.mark.parametrize(("role", "roles", "required_checks", "state"), [
    ("builder", None, [{"name": "tests"}], "fail"),
    ("verifier", None, [], "fail"),
    ("verifier", None, [{"name": "tests"}], "pass"),
    ("verifier", ["qa"], [{"name": "tests"}], "fail"),
], ids=["no-verifier", "no-required-checks", "complete", "configured-roles-replace-default"])
async def test_auto_merge_requirements(database, tmp_path, role, roles, required_checks, state):
    await team(database, ("codex-cli", role, None), merge_policy="auto", verifier_roles=roles,
               delivery_policy={"required_checks": required_checks})

    [row] = await scopes._auto_merge_requirements(context(database, tmp_path))

    assert row.state == state


def dedicated_agent(monkeypatch, home: Path):
    monkeypatch.setattr(harnesses.pwd, "getpwnam", lambda name: SimpleNamespace(pw_dir=str(home)))


@pytest.mark.asyncio
async def test_dedicated_harness_uses_agent_home_contextvar(database, tmp_path, monkeypatch):
    agent_home = tmp_path / "agent"
    for login in (".claude/.credentials.json", ".codex/auth.json"):
        (agent_home / login).parent.mkdir(parents=True, exist_ok=True)
        (agent_home / login).write_text("{}", encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "controller-codex"))  # the controller's own setting is not read
    dedicated_agent(monkeypatch, agent_home)
    homes = []
    real_login_file = harnesses._login_file
    monkeypatch.setattr(harnesses, "_login_file", lambda provider: homes.append(get_user_home())
                        or real_login_file(provider))
    await team(database, ("claude-code", "builder", None), ("codex-cli", "builder", None), ("pi-cli", "builder", None))

    rows = by_subject(await harnesses._login(context(database, tmp_path, "dedicated")))

    assert homes == [agent_home] * 4 and _scope_home.get() is None  # readability precheck and verdict, per provider
    assert (rows["provider:claude-code"].state, rows["provider:codex-cli"].state) == ("pass", "pass")
    pi = rows["provider:pi-cli"]  # a provider whose paths do not follow the scope stays unknown
    assert (pi.state, pi.evidence) == ("unknown", {
        "reason": "agent home not readable through the scope context", "observation": "not_measurable",
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["codex-expiry", "antigravity-onboarding", "muse-agent-mail"])
async def test_dedicated_reads_the_agent_home_not_the_controllers(database, tmp_path, monkeypatch, case):
    """Only the controller's home holds a passing state, so reading it instead of the agent's would pass."""
    from app.services import agent_mail_install_service as mail
    controller, agent = tmp_path / "controller", tmp_path / "agent"
    agent.mkdir()
    monkeypatch.setenv("HOME", str(controller))
    for variable in ("CODEX_HOME", "MUSE_CONFIG_DIR"):
        monkeypatch.delenv(variable, raising=False)
    dedicated_agent(monkeypatch, agent)
    if case == "codex-expiry":
        codex_login(agent / ".codex", NOW - timedelta(days=1))
        codex_login(controller / ".codex", NOW + timedelta(days=30))
        provider, check = "codex-cli", harnesses._codex_login_expiry
    elif case == "antigravity-onboarding":
        signal = controller / ".gemini/antigravity-cli/cache/onboarding.json"
        signal.parent.mkdir(parents=True)
        signal.write_text(json.dumps({"onboardingComplete": True}), encoding="utf-8")
        provider, check = "antigravity-cli", harnesses._login
    else:
        settings_file = controller / ".config/muse/settings.json"
        settings_file.parent.mkdir(parents=True)
        settings_file.write_text(json.dumps({
            "mcpServers": {mail.MCP_SERVER_NAME: mail._muse_mcp_entry()},
            "hooks": {event: [mail._muse_hook_entry(slug)] for event, slug in mail.MUSE_MAIL_HOOK_EVENTS.items()},
        }), encoding="utf-8")
        provider, check = "muse-cli", harnesses._agent_mail
    await team(database, (provider, "builder", None))

    [row] = await check(context(database, tmp_path, "dedicated"))

    assert (row.subject, row.state) == (f"provider:{provider}", "fail")


DENIED = ("unknown", "permission denied")


@pytest.mark.asyncio
@pytest.mark.skipif(__import__("os").geteuid() == 0, reason="root reads every mode")
@pytest.mark.parametrize(("provider", "check", "relative", "content", "missing", "readable", "unreadable"), [
    ("claude-code", "_login", ".claude/.credentials.json", {}, "unknown", "pass", ("pass", None)),
    ("codex-cli", "_login", ".codex/auth.json", {}, "unknown", "pass", ("pass", None)),
    ("antigravity-cli", "_login", ".gemini/antigravity-cli/cache/onboarding.json", {"onboardingComplete": True},
     "fail", "pass", DENIED),
    ("claude-code", "_agent_mail", ".claude/settings.json", {}, "fail", "fail", DENIED),
    ("muse-cli", "_agent_mail", ".config/muse/settings.json", {}, "fail", "fail", DENIED),
    ("antigravity-cli", "_agent_mail", ".gemini/config/mcp_config.json", {}, "fail", "fail", DENIED),
])
async def test_dedicated_unreadable_evidence_is_unknown(database, tmp_path, monkeypatch, provider, check, relative,
                                                        content, missing, readable, unreadable):
    """V1 on #2110: denied access proves neither a login nor a missing installation; a missing file still does.
    #2880: a Claude Code or Codex login verdict needs only that the file exists."""
    agent = tmp_path / "agent"
    agent.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "controller"))
    for variable in ("CODEX_HOME", "MUSE_CONFIG_DIR"):
        monkeypatch.delenv(variable, raising=False)
    dedicated_agent(monkeypatch, agent)
    await team(database, (provider, "builder", None))
    evidence = agent / relative

    async def outcome():
        [row] = await getattr(harnesses, check)(context(database, tmp_path, "dedicated"))
        assert row.subject == f"provider:{provider}"
        return row.state, row.evidence.get("reason")

    state, reason = await outcome()
    assert state == missing and reason != "permission denied"
    evidence.parent.mkdir(parents=True)
    evidence.write_text(json.dumps(content), encoding="utf-8")
    assert (await outcome())[0] == readable
    try:
        evidence.chmod(0)
        assert await outcome() == unreadable
        if (provider, check) == ("codex-cli", "_login"):  # the expiry is in the content of the same file
            [expiry] = await harnesses._codex_login_expiry(context(database, tmp_path, "dedicated"))
            assert (expiry.state, expiry.summary) == ("unknown", "The Codex login could not be read")
        evidence.chmod(0o600)
        evidence.parent.chmod(0)  # the file is there, but its folder cannot be searched
        assert await outcome() == DENIED
    finally:
        evidence.parent.chmod(0o700)
        evidence.chmod(0o600)


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider", "relative", "installed"), [
    ("claude-code", ".claude/settings.json", ("pass", None)),
    ("muse-cli", ".config/muse/settings.json", ("pass", None)),
    ("antigravity-cli", ".gemini/config/mcp_config.json", ("fail", ANTIGRAVITY_UNPROVEN_GATES[0])),  # by design
])
async def test_dedicated_agent_mail_judges_the_settings_it_read(database, tmp_path, monkeypatch, provider, relative,
                                                                installed):
    """V1 on #2110: a settings read that fails is unknown, not "not installed"; a missing or readable file still judges."""
    from app.services import agent_mail_install_service as mail
    agent = tmp_path / "agent"
    agent.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "controller"))
    monkeypatch.delenv("MUSE_CONFIG_DIR", raising=False)
    dedicated_agent(monkeypatch, agent)
    await team(database, (provider, "builder", None))
    evidence = agent / relative

    async def outcome():
        [row] = await harnesses._agent_mail(context(database, tmp_path, "dedicated"))
        assert row.subject == f"provider:{provider}"
        return row.state, row.evidence.get("reason")

    async def install():
        evidence.parent.mkdir(parents=True, exist_ok=True)
        if provider == "claude-code":  # the real installer, writing into the agent home
            token = _scope_home.set(agent)
            try:
                await mail.apply_claude_code_install(None)
            finally:
                _scope_home.reset(token)
            return
        if provider == "muse-cli":
            evidence.write_text(json.dumps({
                "mcpServers": {mail.MCP_SERVER_NAME: mail._muse_mcp_entry()},
                "hooks": {event: [mail._muse_hook_entry(slug)] for event, slug in mail.MUSE_MAIL_HOOK_EVENTS.items()},
            }), encoding="utf-8")
            return
        hooks = {}
        mail._set_antigravity_hooks(hooks, True)
        evidence.write_text(json.dumps({"mcpServers": {mail.ANTIGRAVITY_MCP_SERVER_KEY: mail._antigravity_mcp_entry()}}),
                            encoding="utf-8")
        (evidence.parent / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")

    missing = await outcome()
    evidence.parent.mkdir(parents=True)
    evidence.write_text("{}", encoding="utf-8")
    readable = await outcome()  # readable, without Agent Mail
    await install()
    assert await outcome() == installed
    assert missing == readable and readable[0] == "fail" and readable != installed
    real_read_text = Path.read_text

    def failing_read(path, *args, **kwargs):
        if path == evidence:
            raise OSError(5, "Input/output error")
        return real_read_text(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", failing_read)
        assert await outcome() == ("unknown", "settings could not be read")
    evidence.unlink()
    evidence.mkdir()  # a folder where the settings file belongs
    assert await outcome() == ("unknown", "settings could not be read")


@pytest.mark.asyncio
async def test_dedicated_claude_mcp_entry_must_be_valid(database, tmp_path, monkeypatch):
    """V1 on #2110: an entry the shared MCP reader rejects is unknown, never installed, and its value is not echoed."""
    from app.services import agent_mail_install_service as mail
    agent = tmp_path / "agent"
    agent.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "controller"))
    dedicated_agent(monkeypatch, agent)
    await team(database, ("claude-code", "builder", None))
    token = _scope_home.set(agent)
    try:
        await mail.apply_claude_code_install(None)
    finally:
        _scope_home.reset(token)
    config_file = agent / ".claude.json"
    config = json.loads(config_file.read_text(encoding="utf-8"))

    async def outcome(entry):
        servers = dict(config["mcpServers"])
        if entry is None:
            servers.pop(mail.MCP_SERVER_NAME)
        elif entry != "valid":
            servers[mail.MCP_SERVER_NAME] = entry
        config_file.write_text(json.dumps({**config, "mcpServers": servers}), encoding="utf-8")
        [row] = await harnesses._agent_mail(context(database, tmp_path, "dedicated"))
        assert row.subject == "provider:claude-code"
        return row

    assert (await outcome("valid")).state == "pass"
    for malformed in (True, {"command": "private-command-value", "args": 5}):
        row = await outcome(malformed)
        assert (row.state, row.evidence) == ("unknown", {"reason": "MCP entry is malformed"})
        assert "private-command-value" not in f"{row.summary} {row.evidence} {row.fix}"
    assert (await outcome(None)).state == "fail"


@pytest.mark.asyncio
async def test_dedicated_onboarding_signal_must_be_readable(database, tmp_path, monkeypatch):
    """V2 on #2110: a signal that exists but cannot be read as a regular file is unknown; the launch gate stays False."""
    from app.services.providers import antigravity_cli
    agent = tmp_path / "agent"
    agent.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "controller"))
    dedicated_agent(monkeypatch, agent)
    await team(database, ("antigravity-cli", "builder", None))
    signal = agent / ".gemini/antigravity-cli/cache/onboarding.json"

    async def outcome():
        [row] = await harnesses._login(context(database, tmp_path, "dedicated"))
        assert row.subject == "provider:antigravity-cli"
        launch_gate = harnesses._in_home(agent, antigravity_cli.antigravity_onboarding_complete)
        return row.state, row.evidence.get("reason"), launch_gate

    assert await outcome() == ("fail", None, False)  # missing
    signal.parent.mkdir(parents=True)
    signal.write_text(json.dumps({"onboardingComplete": False}), encoding="utf-8")
    assert await outcome() == ("fail", None, False)
    signal.write_text(json.dumps({"onboardingComplete": True}), encoding="utf-8")
    assert await outcome() == ("pass", None, True)
    unreadable = ("unknown", "onboarding signal could not be read", False)
    with monkeypatch.context() as patch:
        patch.setattr(antigravity_cli.os, "read", lambda fd, size: (_ for _ in ()).throw(OSError(5, "I/O error")))
        assert await outcome() == unreadable
    target = signal.with_name("elsewhere.json")
    signal.rename(target)
    signal.symlink_to(target)  # refused, never followed
    assert await outcome() == unreadable
    signal.unlink()
    signal.mkdir()  # a folder where the signal belongs
    assert await outcome() == unreadable


@pytest.mark.asyncio
async def test_one_providers_malformed_evidence_keeps_its_siblings(database, tmp_path, monkeypatch):
    """V1 on #2110: a malformed Muse MCP entry is an unknown for Muse alone; Codex keeps its own reading."""
    from app.services import agent_mail_install_service as mail
    agent = tmp_path / "agent"
    settings_file = agent / ".config/muse/settings.json"
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text(json.dumps({"mcpServers": {mail.MCP_SERVER_NAME: {"args": None}}}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "controller"))
    monkeypatch.delenv("MUSE_CONFIG_DIR", raising=False)
    dedicated_agent(monkeypatch, agent)
    await team(database, ("codex-cli", "builder", None), ("muse-cli", "reviewer", None))

    rows = await harnesses._agent_mail(context(database, tmp_path, "dedicated"))

    assert sorted((row.subject, row.state, row.evidence.get("reason")) for row in rows) == [
        ("provider:codex-cli", "unknown", "requires running as the agent user"),
        ("provider:muse-cli", "unknown", "TypeError"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("check", "provider"), [("_binary", "claude-code"), ("_agent_mail", "codex-cli")])
async def test_dedicated_harness_binary_subresult_unknown(database, tmp_path, monkeypatch, check, provider):
    dedicated_agent(monkeypatch, tmp_path)
    await team(database, (provider, "builder", None))

    [row] = await getattr(harnesses, check)(context(database, tmp_path, "dedicated"))

    assert (row.state, row.evidence) == ("unknown", {
        "reason": "requires running as the agent user", "observation": "not_measurable",
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("login_file", [False, True], ids=["unsupported-login-detection", "missing-login-file"])
async def test_login_detection_limits_are_not_measurable(database, tmp_path, monkeypatch, login_file):
    await team(database, ("claude-code", "builder", None))
    monkeypatch.setattr(harnesses, "_login_file", lambda _: tmp_path / "absent" if login_file else None)

    [row] = await harnesses._login(context(database, tmp_path))

    assert row.state == "unknown"
    assert row.evidence.get("observation") == "not_measurable"


@pytest.mark.asyncio
@pytest.mark.skipif(__import__("os").geteuid() == 0, reason="root reads every mode")
@pytest.mark.parametrize(("mode", "login", "agent_mail"), [
    (0o100, ("pass", None), ("fail", "Claude Code Agent Mail MCP is not installed")),
    (0o600, ("unknown", "agent home not readable"), ("unknown", "agent home not readable")),
], ids=["traverse-only", "no-traverse"])
async def test_dedicated_agent_home_needs_traverse_only(database, tmp_path, monkeypatch, mode, login, agent_mail):
    """#2613: the checks open known files, so a 0710 home works. The owner's bits stand in for the group's here."""
    agent = tmp_path / "agent"
    (agent / ".claude").mkdir(parents=True)
    (agent / ".claude" / ".credentials.json").write_text("{}", encoding="utf-8")
    dedicated_agent(monkeypatch, agent)
    await team(database, ("claude-code", "builder", None))
    try:
        agent.chmod(mode)
        for check, expected in ((harnesses._login, login), (harnesses._agent_mail, agent_mail)):
            [row] = await check(context(database, tmp_path, "dedicated"))
            assert (row.subject, row.state, row.evidence.get("reason")) == ("provider:claude-code", *expected)
    finally:
        agent.chmod(0o700)


def codex_token(expires: datetime | bool) -> str:
    expiry = int(expires.timestamp()) if isinstance(expires, datetime) else expires
    payload = base64.urlsafe_b64encode(json.dumps({"exp": expiry}).encode()).decode().rstrip("=")
    return f"header.{payload}.private-signature-value"


def codex_login(home: Path, expires: datetime, *, refresh: bool = False) -> str:
    token = codex_token(expires)
    tokens = {"id_token": codex_token(expires - timedelta(days=60)), "access_token": token}
    if refresh:
        tokens["refresh_token"] = "fake-refresh-value"
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text(json.dumps({"tokens": tokens}), encoding="utf-8")
    return token


async def assert_setup_codex_expiry(monkeypatch, ctx, state, expected_status):
    from app.services.factory_setup import preflight
    from app.services.factory_setup.contracts import SetupRequest

    async def ready(_ctx, *, selected):
        assert selected == "codex-cli"
        return [harnesses.Reading("pass", "Fixture ready")]

    monkeypatch.setattr(harnesses, "_binary", ready)
    monkeypatch.setattr(harnesses, "_agent_mail", ready)
    request = SetupRequest(repo_owner="example", repo_name="project", harness="codex-cli")
    checks = await preflight.harness_checks(request, ctx.layout)
    check = checks["harness.codex_login_expiry"]
    remedy = "No action required." if expected_status == "ready" else "Run codex login."
    assert (check.status, check.code, check.remedy) == (
        expected_status, f"harness_codex_login_expiry_{state}", remedy)


@pytest.mark.asyncio
@pytest.mark.parametrize(("days", "refresh", "state", "setup_status"), [
    (-1, False, "fail", "blocked"), (-1, True, "warn", "ready"),
    (3, False, "warn", "ready"), (30, True, "pass", "ready"),
])
async def test_codex_login_expiry_without_token_value(database, tmp_path, monkeypatch, caplog, days, refresh,
                                                       state, setup_status):
    ctx = context(database, tmp_path)
    ctx.now = datetime.now(UTC)
    expires = ctx.now + timedelta(days=days)
    token = codex_login(tmp_path / "codex", expires, refresh=refresh)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    await team(database, ("codex-cli", "builder", None))

    [row] = await harnesses._codex_login_expiry(ctx)

    assert row.state == state
    assert row.evidence == {"expires_at": expires.date().isoformat()}
    if state in {"warn", "fail"}:
        assert row.fix.text == "Log in to Codex again as the agent user: codex login"
    assert token.split(".")[1] not in repr(row) + caplog.text
    assert "fake-refresh-value" not in repr(row) + caplog.text
    await assert_setup_codex_expiry(monkeypatch, ctx, state, setup_status)


@pytest.mark.asyncio
@pytest.mark.parametrize(("document", "state", "setup_status"), [
    ({}, "unknown", "unknown"), ({"OPENAI_API_KEY": "fake-key"}, "pass", "ready"),
    ({"tokens": {"access_token": "invalid-token", "refresh_token": "fake-refresh-value"}}, "unknown", "unknown"),
    ({"tokens": {"access_token": codex_token(True), "refresh_token": "fake-refresh-value"}}, "unknown", "unknown"),
    ({"tokens": {"access_token": codex_token(NOW - timedelta(days=1)), "refresh_token": ""}}, "fail", "blocked"),
    ({"tokens": {"id_token": codex_token(NOW + timedelta(days=30))}}, "unknown", "unknown"),
])
async def test_codex_login_needs_affirmative_evidence(database, tmp_path, monkeypatch, document, state, setup_status):
    (tmp_path / "codex").mkdir()
    (tmp_path / "codex/auth.json").write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    await team(database, ("codex-cli", "builder", None))
    ctx = context(database, tmp_path)

    [row] = await harnesses._codex_login_expiry(ctx)

    assert row.state == state
    await assert_setup_codex_expiry(monkeypatch, ctx, state, setup_status)


@pytest.mark.asyncio
@pytest.mark.parametrize(("repository", "mode", "auth", "state"), [
    ({"permissions": {"admin": False}}, "quick_start", "ambient", "pass"),
    ({"permissions": {"admin": True}}, "quick_start", "ambient", "warn"),
    ({"permissions": {}}, "quick_start", "ambient", "unknown"),
    ({"permissions": {"admin": False}}, "dedicated", "ambient", "unknown"),
    ({"permissions": {"admin": False}}, "quick_start", "app", "unknown"),
], ids=["no-admin", "admin", "unreported", "dedicated", "app"])
async def test_agent_token_rights_need_an_explicit_answer_for_the_agents(database, tmp_path, monkeypatch,
                                                                       repository, mode, auth, state):
    fake_github(monkeypatch, repository=repository)
    await team(database, github_auth_mode=auth)

    [row] = await git_github._agent_token_rights(context(database, tmp_path, mode))

    assert row.state == state


@pytest.mark.asyncio
@pytest.mark.parametrize(("system", "state"), [(["*"], "pass"), (["*", ""], "fail"), (None, "unknown")],
                         ids=["wildcard", "wildcard-then-reset", "unreadable"])
async def test_safe_directory_honours_resets_and_unreadable_config(database, tmp_path, monkeypatch, system, state):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(git_github, "_git_config_values",
                        lambda *scope, home=None: system if scope == ("--system",) else [])
    monkeypatch.setattr(git_github, "_owner", lambda path: -1)  # owned by another user
    await team(database, repo_path=str(tmp_path))

    [row] = await git_github._safe_directory(context(database, tmp_path))

    assert (row.subject, row.state) == (str(tmp_path), state)


@pytest.mark.asyncio
async def test_safe_directory_covers_the_supervisors_that_run(database, tmp_path, monkeypatch):
    """#3571: the controller's user owns these folders, and a Supervisor works there as the agents' user."""
    folders = {state: str(tmp_path / "supervisors" / state) for state in ("trusted", "refused", "ended")}
    monkeypatch.setattr(git_github.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=os.getuid() + 1, pw_dir="/agent"))
    monkeypatch.setattr(git_github, "_protected_values",
                        lambda home: [folders["trusted"]] if home == Path("/agent") else [])
    monkeypatch.setattr(git_github, "_owner", lambda path: os.getuid())
    scope_id = await team(database, repo_path=folders["trusted"])
    async with database() as session:
        session.add_all([SupervisorSession(
            actor_id=number, owner_user_id=1, preset_id=1, scope_id=scope_id, provider="codex-cli", state="running",
            checkout_path=path, ended_at=NOW.replace(tzinfo=None) if state == "ended" else None,
        ) for number, (state, path) in enumerate(folders.items(), 1)])
        session.add(SupervisorSession(actor_id=9, owner_user_id=1, preset_id=1, scope_id=scope_id, provider="codex-cli"))
        await session.commit()

    refused, trusted = await git_github._safe_directory(context(database, tmp_path, "dedicated"))

    assert (trusted.subject, trusted.state) == (folders["trusted"], "pass")
    assert (refused.subject, refused.state) == (folders["refused"], "fail")
    assert refused.fix.text == f"sudo -u agent -H git config --global --add safe.directory {folders['refused']}"


@pytest.mark.asyncio
@pytest.mark.parametrize(("included", "state"), [
    ('[include]\n\tpath = ~/extra\n', "fail"),             # the included file resets the wildcard
    ('[includeIf "gitdir:/elsewhere/"]\n\tpath = extra\n', "unknown"),  # depends on the workspace opened
], ids=["included-reset", "conditional-include"])
async def test_safe_directory_reads_included_config(database, tmp_path, monkeypatch, included, state):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[safe]\n\tdirectory = *\n" + included, encoding="utf-8")
    (home / "extra").write_text("[safe]\n\tdirectory =\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    real = git_github._git_config_values
    monkeypatch.setattr(git_github, "_git_config_values",  # the host's system config stays out of the fixture
                        lambda *scope, home=None: [] if scope == ("--system",) else real(*scope, home=home))
    monkeypatch.setattr(git_github, "_owner", lambda path: -1)
    await team(database, repo_path=str(tmp_path))

    [row] = await git_github._safe_directory(context(database, tmp_path))

    assert row.state == state


@pytest.mark.asyncio
async def test_one_scope_credential_failure_keeps_its_siblings(database, tmp_path, monkeypatch):
    fake_github(monkeypatch, repository={"default_branch": "main"})
    app = await team(database, github_auth_mode="app")  # no installation id
    token = await team(database, github_auth_mode="ambient")
    monkeypatch.setattr(settings, "github_token", "fake-token")

    rows = by_subject(await git_github._repo_fetchable(context(database, tmp_path)))
    auth = await git_github._auth(context(database, tmp_path))

    assert (rows[f"scope:{app}"].state, rows[f"scope:{token}"].state) == ("unknown", "pass")
    assert rows[f"scope:{app}"].summary == "The scope's GitHub credential is not available"
    assert (auth.state, auth.evidence) == ("fail", {"scopes": f"scope:{app}"})

    async def broken(ctx, item):
        raise RuntimeError("read failed")
    monkeypatch.setattr(git_github, "_repository", broken)
    rows = await git_github._repo_fetchable(context(database, tmp_path))
    assert {(row.subject, row.state) for row in rows} == {(f"scope:{app}", "unknown"), (f"scope:{token}", "unknown")}


@pytest.mark.asyncio
@pytest.mark.parametrize("repo_fails", [False, True], ids=["success", "transient-error"])
async def test_github_reads_share_each_scope_observation_for_one_run(database, tmp_path, monkeypatch, repo_fails):
    first = await team(database, ("claude-code", "builder", ["lane"]), base_ref="origin/HEAD", dispatch_label="ready")
    second = await team(database, ("codex-cli", "builder", ["lane"]), base_ref="origin/HEAD", dispatch_label="ready")
    calls = Counter()

    async def record(scope, kind):
        calls[scope, kind] += 1
        await asyncio.sleep(0)

    async def token(scope, _ctx):
        await record(scope.id, "credential")
        return str(scope.id)

    class FixtureGitHub:
        def __init__(self, credential):
            self.scope = int(credential)

        async def get_repository(self, _owner, _repo, *, token):
            await record(self.scope, "repository")
            if repo_fails and self.scope == first:
                raise httpx.TransportError("synthetic GitHub read failed")
            return {"default_branch": "main", "permissions": {"admin": False}}

        async def get_ref(self, _owner, _repo, branch, *, token):
            assert branch == "main"
            await record(self.scope, "ref")
            return "fixture-ref"

        async def list_repo_labels(self, _owner, _repo):
            await record(self.scope, "labels")
            return ["Ready", "lane"] if self.scope == first else ["ready"]  # #3670: one label for GitHub

    monkeypatch.setattr(git_github, "_scope_token", token)
    monkeypatch.setattr(git_github, "github_client", FixtureGitHub)
    registry = (*git_github.CHECKS, *scopes.CHECKS)
    ids = {"github.repo_fetchable", "github.base_branch", "github.agent_token_rights",
           "scope.ready_label", "scope.lane_labels"}

    for run in (1, 2):
        rows = await engine._run_checks(context(database, tmp_path), registry, ids=ids)
        indexed = {(row.id, row.subject): row for row in rows}
        assert indexed["scope.lane_labels", f"scope:{first}"].state == "pass"
        assert indexed["scope.lane_labels", f"scope:{second}"].state == "fail"
        assert indexed["scope.ready_label", f"scope:{first}"].state == "pass"
        if repo_fails:
            plain = indexed["github.repo_fetchable", f"scope:{first}"]
            retry = indexed["github.agent_token_rights", f"scope:{first}"]
            assert (plain.state, plain.fix) == ("unknown", None)
            assert (retry.state, retry.fix.action_id) == ("unknown", "refresh_checks")
        assert indexed["github.base_branch", f"scope:{second}"].state == "pass"
        for scope in (first, second):
            assert {kind: calls[scope, kind] for kind in ("credential", "repository", "labels")} == {
                "credential": run, "repository": run, "labels": run,
            }


@pytest.mark.asyncio
async def test_multi_user_database_checks_unknown_without_database(tmp_path):
    rows = await engine._run_checks(
        context(None, tmp_path), multi_user.CHECKS, ids={"users.first_admin", "users.every_team_has_director"},
    )

    assert {row.id for row in rows} == {"users.first_admin", "users.every_team_has_director"}
    assert {(row.state, row.severity, row.summary) for row in rows} == {
        ("unknown", "recommended", "available after multi-user step 1/2")}
