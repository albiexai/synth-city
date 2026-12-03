"""Tests for mixed-provider tmux discovery."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest


@pytest.fixture
def opencode_member_argv(monkeypatch):
    # OpenCode discovery needs the pane process's readable argv (#731). Give the
    # synthetic PID 444 an explicit member argv so the test never reads host /proc.
    from app.services.providers import opencode_cli

    argv = {444: ["/usr/local/bin/opencode", "/repo/d", "--standalone", "--session", "ses_fixture"]}
    monkeypatch.setattr(opencode_cli.opencode_process_identity, "read_argv", lambda pid: argv.get(pid))


@pytest.mark.invariant
def test_discover_agent_sessions_returns_mixed_providers(opencode_member_argv):
    from app.services.agent_bridge.discovery import discover_agent_sessions

    tmux_output = "\n".join([
        "claudeproj:0.0|claudeproj|main|%1|/repo/a|111|claude",
        "codexproj:0.0|codexproj|main|%2|/repo/b|222|codex",
        "copilotproj:0.0|copilotproj|main|%3|/repo/c|333|copilot",
        "opencodeproj:0.0|opencodeproj|main|%4|/repo/d|444|opencode",
        "shell:0.0|shell|main|%5|/repo/e|555|bash",
    ])

    with patch("app.services.agent_bridge.discovery.subprocess.run") as run:
        run.return_value = SimpleNamespace(returncode=0, stdout=tmux_output, stderr="")
        sessions = discover_agent_sessions()

    assert [session["provider"] for session in sessions] == [
        "claude-code",
        "codex-cli",
        "copilot-cli",
        "opencode-cli",
    ]
    assert sessions[0]["provider_display_name"] == "Claude Code"
    assert sessions[1]["provider_display_name"] == "Codex"
    assert sessions[2]["provider_display_name"] == "GitHub Copilot CLI"
    assert sessions[3]["provider_display_name"] == "OpenCode CLI"


def test_discover_agent_sessions_can_filter_provider(opencode_member_argv):
    from app.services.agent_bridge.discovery import discover_agent_sessions

    tmux_output = "\n".join([
        "claudeproj:0.0|claudeproj|main|%1|/repo/a|111|claude",
        "codexproj:0.0|codexproj|main|%2|/repo/b|222|codex",
        "copilotproj:0.0|copilotproj|main|%3|/repo/c|333|copilot",
        "opencodeproj:0.0|opencodeproj|main|%4|/repo/d|444|opencode",
    ])

    with patch("app.services.agent_bridge.discovery.subprocess.run") as run:
        run.return_value = SimpleNamespace(returncode=0, stdout=tmux_output, stderr="")
        sessions = discover_agent_sessions("codex-cli")

    assert len(sessions) == 1
    assert sessions[0]["provider"] == "codex-cli"


@pytest.mark.invariant
def test_discover_agent_sessions_includes_team_environment():
    from app.services.agent_bridge.discovery import discover_agent_sessions

    tmux_output = "snazzyemail:0.0|snazzyemail|main|%1|/repo/a|111|codex"
    env_output = "\n".join(
        [
            "SYNTH_CITY_TEAM_PRESET_ID=10",
            "SYNTH_CITY_TEAM_PRESET_NAME=SnazzyEmail",
            "SYNTH_CITY_TEAM_SLOT_ID=20",
            "SYNTH_CITY_TEAM_SLOT_NAME=Lead Developer",
            "SYNTH_CITY_TEAM_SLOT_ROLE=lead developer",
            "SYNTH_CITY_TEAM_SLOT_COLOR=green",
        ]
    )

    def fake_run(args, **_kwargs):
        if args[:2] == ["tmux", "list-panes"]:
            return SimpleNamespace(returncode=0, stdout=tmux_output, stderr="")
        if args[:2] == ["tmux", "show-environment"]:
            return SimpleNamespace(returncode=0, stdout=env_output, stderr="")
        raise AssertionError(args)

    with patch("app.services.agent_bridge.discovery.subprocess.run", side_effect=fake_run):
        sessions = discover_agent_sessions("codex-cli")

    assert sessions == [
        {
            "provider": "codex-cli",
            "provider_display_name": "Codex",
            "tmux_target": "snazzyemail:0.0",
            "session_name": "snazzyemail",
            "window_name": "main",
            "pane_id": "%1",
            "cwd": "/repo/a",
            "pid": "111",
            "status": "active",
            "team_preset_id": 10,
            "team_preset_name": "SnazzyEmail",
            "team_slot_id": 20,
            "team_slot_name": "Lead Developer",
            "team_slot_role": "lead developer",
            "team_slot_color": "green",
        }
    ]
@pytest.mark.invariant
def test_team_environment_accepts_only_the_new_namespace():
    from app.services.agent_bridge.discovery import _parse_tmux_environment

    old = "CLAUDE_DECK_TEAM_PRESET_ID=81\nCLAUDE_DECK_TEAM_SLOT_ID=82\nCLAUDE_DECK_TEAM_SLOT_NAME=Old"
    new = "SYNTH_CITY_TEAM_PRESET_ID=71\nSYNTH_CITY_TEAM_SLOT_ID=72\nSYNTH_CITY_TEAM_SLOT_NAME=New"
    assert _parse_tmux_environment(old) == {}
    assert _parse_tmux_environment(new + "\n" + old) == {
        "team_preset_id": 71, "team_slot_id": 72, "team_slot_name": "New"}


def test_launch_snapshot_only_follows_the_exact_spawned_pane(monkeypatch, tmp_path):
    from app.services.agent_bridge import discovery, spawn
    from app.services.providers.base import SpawnCommandOptions

    # Same cwd and team context for every row, including a sibling and reused targets.
    panes = "\n".join([
        "repo:1.1|repo|main|%7|/repo|111|codex",
        "repo:1.2|repo|main|%8|/repo|112|codex",
        "repo:1.1|repo|main|%7|/repo|113|codex",
        "repo:1.1|repo|main|%9|/repo|111|codex",
        "repo:1.1|repo|main|%7|/repo|111|claude",
        "other:1.1|other|main|%7|/repo|111|codex",
    ])
    outputs = {
        "new-session": "111|%7|1.1\n",
        "list-panes": panes,
        "show-environment": "SYNTH_CITY_TEAM_SLOT_ID=20\nSYNTH_CITY_MODEL=not-the-launch-model",
    }
    monkeypatch.setattr(spawn, "_spawned_sessions", {})
    monkeypatch.setattr(spawn, "_session_name_for", lambda _: "repo")
    monkeypatch.setattr(spawn.subprocess, "run", lambda argv, **_: SimpleNamespace(
        returncode=0, stdout=outputs[argv[1]], stderr="",
    ))
    spawn.spawn_session("codex-cli", SpawnCommandOptions(
        directory=str(tmp_path), model="gpt-5.5", reasoning_effort="high",
        profile="private-profile", prompt="private prompt",
    ))
    sessions = discovery.discover_agent_sessions()
    assert sessions[0]["launch_metadata"] == {"model": "gpt-5.5", "reasoning_effort": "high"}
    assert all("launch_metadata" not in other for other in sessions[1:])


@pytest.mark.parametrize(("provider", "command", "options", "expected"), [
    ("codex-cli", "codex", {}, None),
    ("copilot-cli", "copilot", {"platform": "bedrock", "reasoning_effort": "unknown"}, None),
    ("codex-cli", "codex", {"model": "gpt-5.5\nprivate text"}, None),
    ("claude-code", "claude", {"platform": "bedrock", "bedrock_model": " vendor.model-v1 "},
     {"platform": "bedrock", "model": "vendor.model-v1"}),
    ("claude-code", "claude", {"platform": "bedrock",
     "bedrock_model": "arn:aws:bedrock:us-east-1:123456789012:inference-profile/private"},
     {"platform": "bedrock"}),
    ("muse-cli", "muse", {"model": " muse-spark-1.3 "}, {"platform": "meta", "model": "muse-spark-1.3"}),
    ("antigravity-cli", "agy", {"reasoning_effort": "max"}, {"platform": "google", "reasoning_effort": "max"}),
])
def test_discovery_only_publishes_applied_public_settings(monkeypatch, tmp_path, provider, command, options, expected):
    from app.services.agent_bridge import discovery, spawn
    from app.services.providers.base import SpawnCommandOptions

    outputs = {
        "new-session": "111|%7|1.1",
        "list-panes": f"repo:1.1|repo|main|%7|/repo|111|{command}",
        "show-environment": "",
    }
    monkeypatch.setattr(spawn, "_spawned_sessions", {})
    monkeypatch.setattr(spawn, "_session_name_for", lambda _: "repo")
    monkeypatch.setattr(spawn.subprocess, "run", lambda argv, **_: SimpleNamespace(
        returncode=0, stdout=outputs[argv[1]], stderr="",
    ))
    spawn.spawn_session(provider, SpawnCommandOptions(directory=str(tmp_path), **options))
    pane, = discovery.discover_agent_sessions(provider)
    if expected is None:
        assert "launch_metadata" not in pane
    else:
        assert pane["launch_metadata"] == expected
