"""Launch prerequisite agreement without host configuration or provider processes."""
import ast
from concurrent.futures import Future
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import provider_readiness_service
from app.services.provider_readiness_service import agent_mail_ready_reason, configuration_readiness
from app.services import provider_operations_service as ops
from app.services.providers import get_providers

NOW = datetime(2026, 10, 4, 12, tzinfo=timezone.utc)


def configured(**changes):
    values = dict(
        claude_code_mcp_installed=True, claude_code_hooks_missing=[],
        codex_cli_available=True, codex_mcp_installed=True, codex_hooks_missing=[],
        copilot_cli_available=True, copilot_mcp_installed=True, copilot_hooks_missing=[],
        opencode_cli_available=True, opencode_mcp_installed=True, opencode_plugin_events_missing=[],
        opencode_version_ready=True,
        pi_mail_ready=True, pi_mail_reason=None, omp_mail_ready=True, omp_mail_reason=None,
        muse_cli_available=True, muse_mcp_installed=True, muse_hooks_missing=[],
        antigravity_cli_available=True, antigravity_mcp_installed=True, antigravity_hooks_missing=[],
    )
    values.update(changes)
    return SimpleNamespace(**values)


@pytest.mark.invariant
def test_binary_and_shared_mail_agreement():
    installed_cases = [True, False, None]
    for installed in installed_cases:
        for provider in get_providers():
            status = configured()
            readiness = configuration_readiness(provider.id, provider.display_name, installed, status)
            reason = agent_mail_ready_reason(provider.id, status)
            if provider.id == "omp-cli":
                assert readiness.state == "blocked"
                assert readiness.checks[0].code == "omp_real_provider_unavailable"
                continue
            assert (readiness.state == "ready") == (installed is True and reason is None)
            # Antigravity CLI keeps unproven gates after its Agent Mail install (#736), so a complete snapshot still blocks it.
            assert readiness.state == ("blocked" if installed is False or reason else "ready" if installed else "unknown")


@pytest.mark.invariant
def test_missing_positive_mail_evidence_blocks_launch_without_verified_absence():
    cases = [
        ("claude-code", "claude_code_mcp_installed"), ("codex-cli", "codex_mcp_installed"),
        ("copilot-cli", "copilot_mcp_installed"), ("opencode-cli", "opencode_mcp_installed"),
        ("pi-cli", "pi_mail_ready"),
    ]
    for provider, key in cases:
        status = configured(**{key: False})
        reason = agent_mail_ready_reason(provider, status)
        assert reason
        readiness = configuration_readiness(provider, provider, True, status)
        assert readiness.state == "blocked"
        assert readiness.checks[1].state == "unknown"
        assert "failed probe" in readiness.checks[1].reason


@pytest.mark.invariant
def test_pi_private_wrapper_and_unknown_default_preserved():
    from app.services.agent_team_service import AgentTeamService

    status = configured(pi_mail_ready=False, pi_mail_reason="synthetic-private-diagnostic")
    service = AgentTeamService()
    assert service._agent_mail_ready_reason("pi-cli", status) == "synthetic-private-diagnostic"
    assert agent_mail_ready_reason("unknown", status) is None
    assert "synthetic-private" not in configuration_readiness("pi-cli", "Pi", True, status).model_dump_json()


@pytest.mark.invariant
def test_failed_snapshot_is_unknown_not_credentials_or_ready():
    for provider in get_providers():
        report = ops.catalog(provider, ops.Snapshot({provider.id: True}, None, NOW, NOW, 0, True))
        assert report.readiness.configuration.state == ("blocked" if provider.id == "omp-cli" else "unknown")
        assert report.readiness.credentials.state == "unknown"
        assert report.readiness.probe_state == "failed"
        assert report.readiness.session.state == "unknown"


@pytest.mark.asyncio
async def test_pending_worker_is_single_flight_after_request_timeout(monkeypatch):
    future = Future()
    class Executor:
        calls = 0
        def submit(self, _):
            self.calls += 1
            return future
    executor = Executor()
    monkeypatch.setattr(ops, "_executor", executor)
    monkeypatch.setattr(ops, "_future", None)
    monkeypatch.setattr(ops, "WAIT_SECONDS", .001)
    assert await ops.readiness_snapshot() is None
    assert await ops.readiness_snapshot() is None
    assert executor.calls == 1
    assert not future.cancelled()
    future.set_result(ops.Snapshot({}, configured(), NOW, NOW, ops.time.monotonic()))
    assert await ops.readiness_snapshot() is future.result()
    assert executor.calls == 1


@pytest.mark.asyncio
async def test_expired_snapshot_starts_one_refresh(monkeypatch):
    old = Future()
    old.set_result(ops.Snapshot({}, None, NOW, NOW, -1000, True))
    fresh = Future()
    fresh.set_result(ops.Snapshot({}, configured(), NOW, NOW, ops.time.monotonic()))
    class Executor:
        calls = 0
        def submit(self, _):
            self.calls += 1
            return fresh
    executor = Executor()
    monkeypatch.setattr(ops, "_future", old)
    monkeypatch.setattr(ops, "_executor", executor)
    assert await ops.readiness_snapshot() is fresh.result()
    assert await ops.readiness_snapshot() is fresh.result()
    assert executor.calls == 1


@pytest.mark.invariant
def test_shared_reason_preserves_all_original_decisions():
    # Reviewed source is immutable; execute only the old pure decision tree.
    import subprocess
    source = subprocess.run(["git", "show", "667841e7e71ea4c1007a4124273bb7c3a6b04869:backend/app/services/agent_team_service.py"], capture_output=True, text=True, check=True).stdout
    node = next(n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef) and n.name == "_agent_mail_ready_reason")
    module = ast.Module(body=[node], type_ignores=[])
    namespace = {"Any": object}
    exec(compile(module, "reviewed-pure-launch-readiness", "exec"), namespace)
    original = namespace["_agent_mail_ready_reason"]
    cases = [configured(), configured(pi_mail_ready=False, pi_mail_reason="fixture reason")]
    for key, value in vars(configured()).items():
        if isinstance(value, bool):
            cases.append(configured(**{key: False}))
        elif isinstance(value, list):
            cases.append(configured(**{key: ["missing"]}))
    # The reviewed tree covers the providers that existed then. A newer provider
    # (muse-cli) has no reviewed decision to preserve; its own tests pin it.
    reviewed = {"claude-code", "codex-cli", "copilot-cli", "opencode-cli", "pi-cli"}
    assert reviewed < {p.id for p in get_providers()}
    for provider in sorted(reviewed) + ["unknown"]:
        for status in cases:
            expected = original(None, provider, status)
            # #730 adds exactly one decision: an available OpenCode CLI whose
            # version is not 2 or later. Every other reviewed decision is kept.
            if provider == "opencode-cli" and status.opencode_cli_available and not status.opencode_version_ready:
                expected = "OpenCode 2 or later is required"
            assert agent_mail_ready_reason(provider, status) == expected


@pytest.mark.invariant
def test_malformed_legacy_snapshot_remains_unknown():
    cases = [
        ("codex_mcp_installed", "true"),
        ("codex_cli_available", 1),
        ("codex_hooks_missing", None),
    ]
    for key, value in cases:
        result = configuration_readiness("codex-cli", "Codex", True, configured(**{key: value}))
        assert result.state == "unknown"
        assert result.checks[1].code == "mail_check_unavailable"


@pytest.mark.invariant
def test_snapshot_exception_has_no_private_projection(monkeypatch):
    def broken(*_, **kwargs):
        raise RuntimeError("synthetic-private-error")
    monkeypatch.setattr(ops, "_observe_install_status", broken)
    monkeypatch.setattr(ops.shutil, "which", lambda _: "/synthetic-private-binary")
    result = ops._collect_snapshot()
    assert result.failed and result.install_status is None
    for provider in get_providers():
        assert "synthetic-private" not in ops.catalog(provider, result).model_dump_json()


@pytest.mark.invariant
def test_malformed_observer_payload_is_unknown(monkeypatch):
    payload_cases = [b"not-json", b"{}", b"[]", b"x" * 8193]
    for payload in payload_cases:
        with monkeypatch.context() as patch:
            patch.setattr(ops.shutil, "which", lambda _: None)
            patch.setattr(ops, "_observe_install_status", lambda: payload)
            result = ops._collect_snapshot()
            assert result.failed and result.install_status is None


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("child_pipe", ["inherited", "closed"])
@pytest.mark.parametrize("failure", ["deadline", "nonzero_exit"])
async def test_observer_failure_cleans_descendants_before_shared_refresh(monkeypatch, tmp_path, child_pipe, failure):
    # Only inert Python processes and temporary markers; never installed CLIs.
    import asyncio
    import json
    import os
    import subprocess
    import sys
    from concurrent.futures import ThreadPoolExecutor

    started, completed = tmp_path / "child-started", tmp_path / "child-completed"
    child = (
        "import os,time; from pathlib import Path; "
        f"Path({str(started)!r}).write_text(str(os.getpid())); "
        f"time.sleep(1.2); Path({str(completed)!r}).write_text('completed')"
    )
    redirects = ", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL" if child_pipe == "closed" else ""
    parent = (
        "import subprocess,sys,time; "
        f"subprocess.Popen([sys.executable,'-c',{child!r}]{redirects}); "
        + ("time.sleep(3)" if failure == "deadline" else "time.sleep(.15); sys.exit(1)")
    )
    real_popen = subprocess.Popen
    observers = []

    def child_exists():
        return started.exists() and Path(f"/proc/{int(started.read_text())}").exists()

    def fixture_popen(command, **kwargs):
        assert command[1:] == ["-m", "app.services.provider_operations_service", "--snapshot"]
        assert kwargs["start_new_session"] is True
        if observers:
            assert observers[0].returncode is not None
            assert not child_exists(), "Refresh overlapped previous probe descendant"
        program = parent if not observers else f"print({json.dumps({k: None for k in ops.INSTALL_FIELDS})!r})"
        # Exercise the exact cleanup supervisor without invoking its real probes.
        supervisor = (
            "import sys; from app.services import provider_operations_service as ops; "
            f"sys.stdout.buffer.write(ops._supervised_observation([sys.executable,'-c',{program!r}]))"
        )
        observer = real_popen([sys.executable, "-c", supervisor], **kwargs)
        observers.append(observer)
        return observer

    monkeypatch.setattr(ops.subprocess, "Popen", fixture_popen)
    monkeypatch.setattr(ops, "get_providers", lambda: [])
    monkeypatch.setattr(ops, "AGGREGATE_SECONDS", .7)
    monkeypatch.setattr(ops, "WAIT_SECONDS", .01)
    monkeypatch.setattr(ops, "_future", None)
    with ThreadPoolExecutor(max_workers=1) as executor:
        monkeypatch.setattr(ops, "_executor", executor)
        assert await ops.readiness_snapshot() is None
        assert await ops.readiness_snapshot() is None
        first = await asyncio.wrap_future(ops._future)
        assert first.failed and started.exists()
        assert observers[0].returncode is not None and not child_exists()
        assert len(observers) == 1 and not completed.exists()
        monkeypatch.setattr(ops, "TTL_SECONDS", 0)
        await ops.readiness_snapshot()
        second = await asyncio.wrap_future(ops._future)
        assert not second.failed and len(observers) == 2
        await asyncio.sleep(1.3)  # Beyond the child's completion marker deadline.
        assert not completed.exists() and not child_exists()
    assert os.getpgrp() != observers[0].pid  # The test runner's group was untouched.


@pytest.mark.asyncio
async def test_observer_allowlist_never_returns_missing_hook_or_pi_diagnostic(monkeypatch):
    from app.services import agent_mail_install_service as install
    async def observe():
        return configured(pi_mail_reason="synthetic-private", codex_hooks_missing=["synthetic-private"])
    monkeypatch.setattr(install, "get_install_status", observe)
    payload = await ops._snapshot_payload()
    assert set(payload) == set(ops.INSTALL_FIELDS)
    assert payload["codex_hooks_missing"] == ["missing"]
    assert "synthetic-private" not in str(payload)


@pytest.mark.invariant
def test_real_launch_plan_configuration_agrees_for_same_snapshot(monkeypatch):
    from app.services.providers import omp_cli
    from app.services import agent_team_service as teams

    monkeypatch.setattr(omp_cli, "isolated_omp_root", Path.cwd)
    monkeypatch.setattr(teams, "isolated_omp_root", Path.cwd)
    installed_cases = [(True,True),(True,False),(False,True),(False,False)]
    provider_cases = [
        ("claude-code","claude_code_mcp_installed"),
        ("codex-cli","codex_mcp_installed"),
        ("copilot-cli","copilot_mcp_installed"),
        ("opencode-cli","opencode_mcp_installed"),
        ("pi-cli","pi_mail_ready"),
        ("omp-cli","omp_mail_ready"),
    ]
    for installed, mail in installed_cases:
        for provider, mail_key in provider_cases:
            with monkeypatch.context() as patch:
                from app.services import agent_team_service as teams
                service = teams.AgentTeamService()
                fake = SimpleNamespace(display_name=provider, get_status=lambda: {"installed":installed})
                patch.setattr(teams, "get_provider", lambda _: fake)
                patch.setattr(service, "_slot_launch_warnings", lambda *_: [])
                patch.setattr(service, "_validate_spawn_options", lambda *_: None)
                slot = SimpleNamespace(id=2, display_name="Synthetic slot", provider=provider, enabled=True, repo_id="fixture",repo_path="/synthetic",repo_name="fixture",launch_options={})
                status = configured(**{mail_key:mail})
                launch = service._plan_slot(slot, None, status)
                readiness = configuration_readiness(provider, provider, installed, status)
                assert (launch.status == "ready") == (readiness.state == "ready")
                if not installed:
                    assert launch.block_code == "provider_unavailable"
                elif not mail:
                    assert launch.block_code == "agent_mail_not_configured"
                    if provider == "omp-cli":
                        assert readiness.state == "blocked"
                        assert readiness.checks[0].code == "agent_mail_not_configured"


@pytest.mark.invariant
def test_opencode_v1_or_unknown_blocks_configuration_with_the_required_reason():
    from app.services.opencode_version import BLOCK_CODE, REASON_REQUIRED

    status = configured(opencode_version_ready=False)
    assert agent_mail_ready_reason("opencode-cli", status) == REASON_REQUIRED
    readiness = configuration_readiness("opencode-cli", "OpenCode CLI", True, status)
    assert readiness.state == "blocked"
    version = readiness.checks[-1]
    assert (version.state, version.code, version.reason) == ("blocked", BLOCK_CODE, REASON_REQUIRED)
    # The Mail check does not repeat the version reason.
    assert REASON_REQUIRED not in readiness.checks[1].reason


@pytest.mark.invariant
def test_opencode_2_adds_no_check_so_the_ready_catalog_is_unchanged():
    readiness = configuration_readiness("opencode-cli", "OpenCode CLI", True, configured())
    assert readiness.state == "ready"
    assert [check.code for check in readiness.checks] == ["binary_installed", "agent_mail_configured"]


@pytest.mark.invariant
def test_opencode_version_evidence_of_the_wrong_type_is_unobserved():
    readiness = configuration_readiness("opencode-cli", "OpenCode CLI", True, configured(opencode_version_ready=None))
    assert readiness.checks[1].code == "mail_check_unavailable"
    assert readiness.state == "unknown"


@pytest.mark.invariant
def test_launch_plan_refuses_opencode_v1_with_its_own_block_code(monkeypatch):
    from app.services import agent_team_service as teams
    from app.services.opencode_version import BLOCK_CODE, REASON_REQUIRED

    service = teams.AgentTeamService()
    fake = SimpleNamespace(display_name="OpenCode CLI", get_status=lambda: {"installed": True})
    monkeypatch.setattr(teams, "get_provider", lambda _: fake)
    monkeypatch.setattr(service, "_slot_launch_warnings", lambda *_: [])
    monkeypatch.setattr(service, "_validate_spawn_options", lambda *_: None)
    slot = SimpleNamespace(id=2, display_name="Synthetic slot", provider="opencode-cli", enabled=True, repo_id="fixture", repo_path="/synthetic", repo_name="fixture", launch_options={})
    launch = service._plan_slot(slot, None, configured(opencode_version_ready=False))
    assert launch.status != "ready"
    assert launch.block_code == BLOCK_CODE
    assert launch.reasons.count(REASON_REQUIRED) == 1
    assert service._blocked_result_status(BLOCK_CODE) == "blocked_opencode_version_unsupported"


UNPROVEN_MAIL = "Agent Mail for Antigravity CLI is installed, but its Mail tool calls and registration are not proven yet"
ONBOARDING = "Complete Antigravity CLI onboarding (terms and data-use choices) once as this user before launching agents"


@pytest.mark.invariant
def test_antigravity_readiness_reasons():
    cases: list[tuple[dict[str, object], str]] = [
        ({"antigravity_cli_available": False}, "Antigravity CLI is not available on this machine"),
        ({"antigravity_mcp_installed": False}, "Antigravity CLI Agent Mail MCP is not installed"),
        ({"antigravity_hooks_missing": ["PreToolUse"]}, "Antigravity CLI Agent Mail hooks are missing"),
        # Installed is still not ready: a Mail tool call through agy is not proven (#736).
        ({}, UNPROVEN_MAIL),
    ]
    for changes, reason in cases:
        status = configured(**changes)
        assert agent_mail_ready_reason("antigravity-cli", status) == reason
        readiness = configuration_readiness("antigravity-cli", "Antigravity CLI", True, status)
        assert readiness.state == "blocked"
        assert [check.code for check in readiness.checks] == ["binary_installed", "agent_mail_not_configured"]


@pytest.mark.invariant
def test_antigravity_legacy_snapshot_is_not_proven():
    # A snapshot from before these fields existed proves neither the binary nor the install.
    legacy = SimpleNamespace(**{k: v for k, v in vars(configured()).items() if k != "antigravity_cli_available"})
    assert agent_mail_ready_reason("antigravity-cli", legacy) == "Antigravity CLI is not available on this machine"
    assert configuration_readiness("antigravity-cli", "Antigravity CLI", True, legacy).state == "unknown"
    older = SimpleNamespace(**{k: v for k, v in vars(configured()).items()
                               if k not in ("antigravity_mcp_installed", "antigravity_hooks_missing")})
    assert agent_mail_ready_reason("antigravity-cli", older) == "Antigravity CLI Agent Mail MCP is not installed"
    assert configuration_readiness("antigravity-cli", "Antigravity CLI", True, older).state == "unknown"


@pytest.fixture
def agy_home(tmp_path, monkeypatch):
    """A scratch HOME. The onboarding signal is cache/onboarding.json, as the Director's human trial
    recorded it on #995 (key names only); readiness only reads it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    cache = tmp_path / ".gemini" / "antigravity-cli" / "cache"
    cache.mkdir(parents=True)
    return cache


@pytest.mark.invariant
def test_antigravity_mail_gate_stays_first_and_unchanged(agy_home):
    # #994 (lifting the Mail gate) is in v4.3: Antigravity stays blocked with the Mail reason, even
    # after onboarding is complete.
    (agy_home / "onboarding.json").write_text('{"onboardingComplete": true}')
    assert provider_readiness_service.ANTIGRAVITY_UNPROVEN_GATES == (UNPROVEN_MAIL,)
    assert agent_mail_ready_reason("antigravity-cli", configured()) == UNPROVEN_MAIL
    assert configuration_readiness("antigravity-cli", "Antigravity CLI", True, configured()).state == "blocked"


@pytest.mark.invariant
def test_antigravity_onboarding_gate_follows_the_recorded_signal(agy_home, monkeypatch):
    monkeypatch.setattr(provider_readiness_service, "ANTIGRAVITY_UNPROVEN_GATES", ())
    assert provider_readiness_service.ANTIGRAVITY_ONBOARDING_REASON == ONBOARDING
    # Missing file: onboarding not completed (fail closed), never an error.
    assert agent_mail_ready_reason("antigravity-cli", configured()) == ONBOARDING
    assert configuration_readiness("antigravity-cli", "Antigravity CLI", True, configured()).state == "blocked"
    (agy_home / "onboarding.json").write_text('{"onboardingComplete": true, "enterpriseOnboardingComplete": false}')
    assert agent_mail_ready_reason("antigravity-cli", configured()) is None
    # The install checks still come first.
    assert agent_mail_ready_reason("antigravity-cli", configured(antigravity_cli_available=False)) == (
        "Antigravity CLI is not available on this machine")


@pytest.mark.invariant
@pytest.mark.parametrize("content", [
    '{"onboardingComplete": false}', '{"onboardingComplete": "true"}', '{"onboardingComplete": 1}', "{}",
    '{"consumerOnboardingComplete": true}', "[true]", "not json", "",
])
def test_antigravity_onboarding_signal_fails_closed(agy_home, content):
    from app.services.providers.antigravity_cli import antigravity_onboarding_complete
    (agy_home / "onboarding.json").write_text(content)
    assert antigravity_onboarding_complete() is False


@pytest.mark.invariant
def test_antigravity_onboarding_signal_refuses_a_symlink_or_an_oversized_file(agy_home, tmp_path):
    from app.services.providers.antigravity_cli import antigravity_onboarding_complete
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text('{"onboardingComplete": true}')
    (agy_home / "onboarding.json").symlink_to(elsewhere)
    assert antigravity_onboarding_complete() is False
    (agy_home / "onboarding.json").unlink()
    (agy_home / "onboarding.json").write_text('{"onboardingComplete": true, "pad": "' + "x" * 70000 + '"}')
    assert antigravity_onboarding_complete() is False


@pytest.mark.invariant
def test_antigravity_onboarding_check_never_opens_sign_in_files_or_writes(agy_home, monkeypatch):
    import builtins
    import os
    from app.services.providers.antigravity_cli import antigravity_onboarding_complete
    (agy_home / "onboarding.json").write_text('{"onboardingComplete": true}')
    before = sorted(str(p) for p in agy_home.parent.parent.parent.rglob("*"))
    opened = []
    real_open, real_os_open = builtins.open, os.open
    monkeypatch.setattr(builtins, "open", lambda path, *a, **k: opened.append(str(path)) or real_open(path, *a, **k))
    monkeypatch.setattr(os, "open", lambda path, flags, *a, **k: opened.append(str(path)) or real_os_open(path, flags, *a, **k))
    assert antigravity_onboarding_complete() is True
    assert opened and all(path.endswith("onboarding.json") for path in opened)
    assert not any("oauth" in path or "credential" in path for path in opened)
    assert sorted(str(p) for p in agy_home.parent.parent.parent.rglob("*")) == before


# Review 5926506377: a deeply nested JSON document under the size cap makes the decoder recurse.
NESTED = "[" * 30000 + "]" * 30000


@pytest.mark.invariant
def test_antigravity_onboarding_signal_survives_a_recursion_bomb(agy_home):
    from app.services.providers.antigravity_cli import antigravity_onboarding_complete
    (agy_home / "onboarding.json").write_text(NESTED)
    assert len(NESTED) < 65536
    assert antigravity_onboarding_complete() is False


@pytest.mark.invariant
def test_antigravity_readiness_stays_blocked_for_a_recursion_bomb(agy_home, monkeypatch):
    monkeypatch.setattr(provider_readiness_service, "ANTIGRAVITY_UNPROVEN_GATES", ())
    (agy_home / "onboarding.json").write_text(NESTED)
    assert agent_mail_ready_reason("antigravity-cli", configured()) == ONBOARDING
    assert configuration_readiness("antigravity-cli", "Antigravity CLI", True, configured()).state == "blocked"
