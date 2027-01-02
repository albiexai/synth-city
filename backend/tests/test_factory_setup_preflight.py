"""Read-only S2 observations with fake GitHub and isolated checkouts."""
# ruff: noqa: F811  (db is a shared pytest fixture)

import json
import subprocess
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.main import app
from app.models.database import AgentTeamPreset
from app.services.agent_team_service import agent_team_service
from app.services.factory_setup import preflight as service, team
from app.services.factory_setup.contracts import FirstSupervisor, SetupRequest, SupervisorWorktree
from app.services.factory_setup.plan import build_plan
from app.services.installation.layout import load_layout
from app.services.principal import Principal
from app.services.user_sessions import USER_SESSION_HEADER, resolve_session_identity
from tests.agent_teams.test_github_verification_service import db as db
from tests.auth_clients import admin
from tests.test_factory_setup_team import accept_and_prepare


LABELS = ["Albiex-Synth-City-Ready", "ALBIEX-SYNTH-CITY-DESIGN"]


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    root = home / "repositories"
    root.mkdir()
    monkeypatch.setattr(settings, "setup_checkout_root", str(root))
    monkeypatch.setattr(settings, "github_token", "fake-polling-credential")
    monkeypatch.setattr(service, "factory_home", lambda: home)
    layout = load_layout(tmp_path / "absent-layout")._replace(errors=[])
    layout = layout._replace(layout=layout.layout.model_copy(update={"mode": "quick_start"}))
    monkeypatch.setattr(service, "load_layout", lambda: layout)
    monkeypatch.setattr(service, "stored_github_ready", AsyncMock(return_value=True))
    monkeypatch.setattr(service, "harness_checks", AsyncMock(return_value={
        "harness.binary": service.Check(status="ready", code="harness_binary_ready", remedy="No action required."),
    }))
    monkeypatch.setattr(service, "supervisor_tmux_problem", lambda: None)
    monkeypatch.setattr(service, "codex_folder_trusted", lambda *_: False)
    monkeypatch.setattr(settings, "supervisor_permission_modes", "unattended,ask")
    remote = AsyncMock()
    remote.get_repository.return_value = {
        "id": 134, "full_name": "Example/Project", "default_branch": "main",
    }
    remote.get_ref.return_value = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": "a" * 40}}
    remote.list_repo_labels.return_value = LABELS
    lookup = AsyncMock(return_value=())

    async def resolve(**kwargs):
        worktree = Path(kwargs["checkout"].path).parent / "supervisors" / "{actor_id}"
        return service.SupervisorResolution(
            supervisor=FirstSupervisor(actor_id=None, expected_binding_version=0,
                                       expected_team_context_key=None, permission_mode="unattended",
                                       model=None, effort=None, session_id=None,
                                       worktree=SupervisorWorktree(path=str(worktree), branch="supervisor/{actor_id}",
                                                                  existing=False)),
            computer_changes=(),
        )

    return root, layout, remote, lookup, resolve


async def inspect(db, scenario, *, owner_user_id=1, **changes):
    _, _, client, lookup, resolver = scenario
    request = SetupRequest(repo_owner="example", repo_name="project", harness="codex-cli", **changes)
    return await service.inspect_setup(db, request, owner_user_id=owner_user_id, provenance_lookup=lookup,
                                       supervisor_resolver=resolver, client=client)


def checkout(scenario):
    root, _, client, _, _ = scenario
    path = root / "Example" / "Project" / "main"
    path.mkdir(parents=True)
    git(path, "init", "-q")
    git(path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-qm", "fixture")
    git(path, "remote", "add", "origin", "https://github.com/Example/Project.git")
    commit = git(path, "rev-parse", "HEAD")
    git(path, "update-ref", "refs/remotes/origin/main", commit)
    client.get_ref.return_value["object"]["sha"] = commit
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize("online,obstruction,expected", [
    (True, None, "repairable"), (False, None, "blocked"),
    (True, "file", "blocked"), (True, "unwritable", "blocked"), (True, "unreadable", "unknown"),
])
async def test_absent_own_checkout_and_labels_repairable_only_online_quick_start(db, scenario, monkeypatch,
                                                                                online, obstruction, expected):
    root, _, remote, _, _ = scenario
    if obstruction == "file":
        (root / "Example").write_text("not a directory")
    elif obstruction == "unwritable":
        access = service.os.access
        monkeypatch.setattr(service.os, "access", lambda path, *args, **kwargs:
                            False if Path(path) == root else access(path, *args, **kwargs))
    elif obstruction == "unreadable":
        stat = Path.stat

        def unreadable(path, *args, **kwargs):
            if path == root:
                raise PermissionError
            return stat(path, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", unreadable)
    monkeypatch.setattr(settings, "test_instance", not online)
    remote.list_repo_labels.return_value = []
    result = await inspect(db, scenario)
    assert result.status == expected
    assert result.checks["checkout"].status == expected
    if expected == "repairable":
        assert result.checks["dispatch_label"].status == expected
        assert result.checks["design_label"].status == expected
        assert set(result.deferred) == {"checkout_identity", "fetch_origin", "push_origin", "local_base"}
        assert result.facts.checkout.clone
        assert result.facts.dispatch_label.create
        assert result.facts.supervisor.permission_mode == "ask"
    else:
        assert result.facts is None
        if not online:
            remote.get_repository.assert_not_awaited()
            assert result.checks["dispatch_label"].status == "unknown"


@pytest.mark.asyncio
async def test_missing_explicit_path_blocks(db, scenario):
    root = scenario[0]
    result = await inspect(db, scenario, repo_path=str(root / "missing"))
    assert result.checks["checkout"].status == "blocked"
    assert result.facts is None
    assert not result.deferred


@pytest.mark.asyncio
@pytest.mark.parametrize("delete_team", [False, True])
async def test_existing_labels_and_checkout_resolve_exact_facts(db, scenario, monkeypatch, tmp_path, delete_team):
    async with admin(app, db) as caller:
        resolved = await resolve_session_identity(db, caller.headers[USER_SESSION_HEADER], datetime.now(timezone.utc), touch=False)
        principal = Principal(resolved.user.id, "admin", "session", "api", session_id=resolved.session_id,
                              sign_in_method=resolved.method)
        await db.commit()
    if delete_team:
        home = Path.home()
        root = home / tmp_path.name
        root.mkdir()
        monkeypatch.setattr(settings, "setup_checkout_root", str(root))
        monkeypatch.setattr(service, "factory_home", lambda: home)
        monkeypatch.setattr(agent_team_service, "_provision_slot_workspace_trust", AsyncMock())
        scenario = (root, *scenario[1:])
    path = checkout(scenario)
    result = await inspect(db, scenario, owner_user_id=principal.user_id)
    assert result.status == "ready"
    facts = result.facts
    assert (facts.repo_owner, facts.repo_name, facts.repository_id) == ("Example", "Project", 134)
    assert facts.checkout.path == str(path)
    assert not facts.checkout.clone
    assert facts.base_commit == git(path, "rev-parse", "HEAD")
    assert facts.dispatch_label.name == LABELS[0]
    assert facts.design_label.name == LABELS[1]
    assert not facts.dispatch_label.create and not facts.design_label.create
    scenario[3].assert_awaited_once_with(owner_user_id=principal.user_id, repository_id=134,
                                         team_name="Project", checkout_path=str(path))
    if delete_team:
        request = SetupRequest(repo_owner="example", repo_name="project", harness="codex-cli")
        plan = build_plan(request, facts)
        setup_id = await accept_and_prepare(db, plan, principal)
        record = await team.apply_team_step(db, plan, setup_id, principal, "team", client=scenario[2])
        await agent_team_service.delete_preset(db, record.team_id)
        assert await db.get(AgentTeamPreset, record.team_id) is None

        real_lookup = (*scenario[:3], partial(team.lookup_provenance, db), scenario[4])
        conflict = await inspect(db, real_lookup, owner_user_id=principal.user_id)
        assert conflict.status == "blocked"
        assert conflict.checks["provenance"] == service.Check(
            "blocked", "setup_provenance_conflict", "Select a new team name.")
        assert conflict.facts is None
        renamed = await inspect(db, real_lookup, owner_user_id=principal.user_id, team_name="New Project")
        assert renamed.status == "ready"
        assert renamed.facts.reused_records == ()
        assert await db.get(AgentTeamPreset, record.team_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("trusted,mode,ready", [(True, "ask", True), (False, "ask", True),
                                                   (True, "full_access", False), (False, "unattended", False)])
async def test_live_supervisor_mode_stays_within_current_limit(db, scenario, monkeypatch, trusted, mode, ready):
    checkout(scenario)
    monkeypatch.setattr(service, "codex_folder_trusted", lambda path: trusted)
    monkeypatch.setattr(settings, "supervisor_permission_modes", "unattended,ask,full_access")
    async def resolve(**kwargs):
        previous = (await scenario[4](**kwargs)).supervisor
        worktree = previous.worktree.model_copy(update={"existing": True, "head_commit": kwargs["base_commit"],
            "identity": kwargs["checkout"].existing})
        return service.SupervisorResolution(previous.model_copy(update={"actor_id": 7, "session_id": 8,
            "permission_mode": mode, "worktree": worktree}), ())
    result = await inspect(db, (*scenario[:4], resolve))
    assert (result.status == "ready") == ready
    if ready:
        assert result.facts.supervisor.permission_mode == mode
    else:
        assert result.facts is None


@pytest.mark.asyncio
@pytest.mark.parametrize("probe,check", [("label_timeout", "dispatch_label"), ("label_none", "dispatch_label"),
                                         ("repository_none", "repository"), ("lookup_timeout", "provenance"),
                                         ("other_team_error", "provenance")])
async def test_unknown_observation_never_produces_facts(db, scenario, probe, check):
    checkout(scenario)
    if probe == "label_timeout":
        scenario[2].list_repo_labels.side_effect = TimeoutError
    elif probe == "label_none":
        scenario[2].list_repo_labels.return_value = None
    elif probe == "repository_none":
        scenario[2].get_repository.return_value = None
    elif probe == "lookup_timeout":
        scenario[3].side_effect = TimeoutError
    else:
        scenario[3].side_effect = team.SetupTeamError("setup_team_conflict")
    result = await inspect(db, scenario)
    assert result.status == "unknown"
    assert result.checks[check].status == "unknown"
    if check == "provenance":
        assert result.checks[check] == service.Check("unknown", "setup_provenance_unknown", "Review setup history and preview again.")
    assert result.facts is None


@pytest.mark.asyncio
@pytest.mark.parametrize("origins", [("git@github.com:Elsewhere/Project.git",),
                                    (" git@github.com:Example/Project.git",),
                                    ("git@github.com:Example/Project.git ",),
                                    ("git@github.com:Example/Project.git\r",),
                                    ("git@github.com:Example/Project.git", "https://github.com/Example/Project.git")])
async def test_wrong_push_origin_blocks_and_deferred_check_refuses_it(db, scenario, origins):
    path = checkout(scenario)
    git(path, "remote", "set-url", "--push", "origin", origins[0])
    for url in origins[1:]:
        git(path, "remote", "set-url", "--push", "--add", "origin", url)
    result = await inspect(db, scenario)
    assert result.checks["push_origin"].status == "blocked"
    assert result.facts is None
    checks, existing = await service.check_checkout(path, "Example", "Project", "main", git(path, "rev-parse", "HEAD"))
    assert checks["push_origin"].status == "blocked"
    assert existing is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,errors", [("dedicated", []), ("quick_start", ["layout: invalid_toml"])])
async def test_unsupported_layout_blocks_before_other_probes(db, scenario, monkeypatch, mode, errors):
    layout = scenario[1]._replace(errors=errors, layout=scenario[1].layout.model_copy(update={"mode": mode}))
    monkeypatch.setattr(service, "load_layout", lambda: layout)
    result = await inspect(db, scenario)
    assert len(result.checks) == 1
    assert result.checks["layout"].status == "blocked"
    assert result.checks["layout"].code == "setup_dedicated_unsupported"
    assert "Add a repository" in result.checks["layout"].remedy
    scenario[2].get_repository.assert_not_awaited()
    service.harness_checks.assert_not_awaited()
    service.stored_github_ready.assert_not_awaited()
    assert result.facts is None


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,restriction,status", [("claude-code", None, "ready"),
    ("codex-cli", None, "ready"), ("codex-cli", "invalid", "unknown"),
    ("codex-cli", "disabled_tools", "blocked"), ("codex-cli", "enabled_tools", "blocked")])
async def test_selected_harness_is_checked_without_an_enabled_team(tmp_path, monkeypatch, provider, restriction, status):
    from app.services import providers, agent_mail_install_service as mail
    from app.services.installation.checks import harnesses

    layout = load_layout(tmp_path / "absent-layout")._replace(errors=[])
    login = tmp_path / "claude-login.json"
    login.write_text("{}")
    selected = []

    def get_provider(name):
        selected.append(name)
        return SimpleNamespace(get_status=lambda: {"installed": True, "version": "1.0"})

    monkeypatch.setattr(providers, "get_provider", get_provider)
    monkeypatch.setattr(harnesses, "_login_file", lambda _: login)
    monkeypatch.setattr(harnesses, "_claude_agent_mail", lambda: SimpleNamespace(
        claude_code_mcp_installed=True, claude_code_hooks_missing=[]))
    if provider == "codex-cli":
        transport = {"type": "stdio", "command": "python", "args": ["fake-shim"], "env": {}}
        expected = {"enabled": True, "transport": transport, "enabled_tools": None, "disabled_tools": None}
        entry = expected.copy()
        if restriction in {"enabled_tools", "disabled_tools"}:
            entry[restriction] = ["unrelated"] if restriction == "enabled_tools" else ["synth_city_whoami", "synth_city_check_inbox"]
        output = "invalid" if restriction == "invalid" else json.dumps(entry)
        monkeypatch.setattr(mail, "_codex_executor", lambda: SimpleNamespace(
            execute=lambda *_args, **_kwargs: SimpleNamespace(exit_code=0, stdout=output)))
        monkeypatch.setattr(mail, "codex_mail_launch", lambda: ((), expected))
        monkeypatch.setattr(mail, "installed_codex_hooks", lambda: list(mail.CODEX_MAIL_HOOK_EVENTS))
        monkeypatch.setattr(harnesses, "_codex_expiry", lambda: None)
    request = SetupRequest(repo_owner="example", repo_name="project", harness=provider)
    checks = await service.harness_checks(request, layout)
    assert selected == [provider]
    assert checks["harness.binary"].status == checks["harness.login"].status == "ready"
    assert checks["harness.agent_mail"].status == status
    for check in checks.values():
        if check.status == "ready":
            assert check.remedy == "No action required."
    if status != "ready":
        assert f"synth-city agent-mail apply {provider} --url {mail.synth_city_base_url()}" in checks["harness.agent_mail"].remedy
