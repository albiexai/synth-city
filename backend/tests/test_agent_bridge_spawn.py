"""Tests for provider-aware tmux spawning."""
import json
import shlex
import tomllib
from inspect import getsource, getsourcefile
from types import SimpleNamespace

import pytest


def test_claude_worktree_uses_generated_session_name_when_blank(monkeypatch, tmp_path):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    calls = []

    def fake_run(args, capture_output=True, text=True, timeout=10):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(spawn, "_session_name_for", lambda directory: "repo-abcd")
    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    spawn.get_spawned_sessions().clear()

    result = spawn.spawn_session(
        "claude-code",
        SpawnCommandOptions(directory=str(tmp_path), mode="worktree"),
    )

    assert result["session_name"] == "repo-abcd"
    assert calls[0][:10] == [
        "tmux",
        "new-session",
        "-d",
        "-s",
        "repo-abcd",
        "-c",
        str(tmp_path),
        "-P",
        "-F",
        spawn._PANE_IDENTITY_FORMAT,
    ]
    assert "--worktree repo-abcd" in calls[0][-1]
    assert spawn.get_spawned_sessions()["repo-abcd"]["worktree_name"] == "repo-abcd"


@pytest.mark.invariant
def test_claude_resume_resolves_directory_from_transcript_cwd(monkeypatch, tmp_path):
    from app.services.agent_bridge import spawn
    from app.services.cc_bridge import spawn as claude_spawn
    from app.services.providers.base import SpawnCommandOptions

    project_dir = tmp_path / "claude-deck"
    project_dir.mkdir()
    project_folder = "-tmp-claude-deck"
    session_id = "session-123"
    transcript_dir = tmp_path / ".claude" / "projects" / project_folder
    transcript_dir.mkdir(parents=True)
    transcript = transcript_dir / f"{session_id}.jsonl"
    transcript.write_text(json.dumps({"cwd": str(project_dir)}) + "\n", encoding="utf-8")

    calls = []

    def fake_run(args, capture_output=True, text=True, timeout=10):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(claude_spawn.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(spawn, "_session_name_for", lambda directory: "claude-deck-abcd")
    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    spawn.get_spawned_sessions().clear()

    result = spawn.spawn_session(
        "claude-code",
        SpawnCommandOptions(
            directory="",
            mode="resume",
            session_id=session_id,
            project_folder=project_folder,
        ),
    )

    assert result["session_name"] == "claude-deck-abcd"
    assert calls[0][:10] == [
        "tmux",
        "new-session",
        "-d",
        "-s",
        "claude-deck-abcd",
        "-c",
        str(project_dir),
        "-P",
        "-F",
        spawn._PANE_IDENTITY_FORMAT,
    ]
    assert "--resume session-123" in calls[0][-1]


@pytest.mark.invariant
def test_claude_resume_requires_a_transcript_for_directory_inference(monkeypatch, tmp_path):
    from app.services.cc_bridge import spawn as claude_spawn

    monkeypatch.setattr(claude_spawn.Path, "home", classmethod(lambda cls: tmp_path))
    with pytest.raises(ValueError, match="provide the directory path explicitly"):
        claude_spawn._resolve_project_directory("-tmp", "session-123")


@pytest.mark.invariant
@pytest.mark.parametrize(
    ("project_folder", "session_id"),
    [
        ("../outside", "session-123"),
        ("-tmp-claude-deck", "../outside"),
        ("-tmp-claude-deck", "session/other"),
    ],
)
def test_claude_resume_rejects_path_segments(monkeypatch, tmp_path, project_folder, session_id):
    from app.services.cc_bridge import spawn as claude_spawn

    monkeypatch.setattr(claude_spawn.Path, "home", classmethod(lambda cls: tmp_path))
    with pytest.raises(ValueError):
        claude_spawn._resolve_project_directory(project_folder, session_id)


@pytest.mark.invariant
def test_claude_resume_rejects_symlink_escapes(monkeypatch, tmp_path):
    from app.services.cc_bridge import spawn as claude_spawn

    projects_root = tmp_path / ".claude" / "projects"
    projects_root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (projects_root / "-escaped-project").symlink_to(outside, target_is_directory=True)
    (projects_root / "-safe-project").mkdir()
    (outside / "session-123.jsonl").write_text(json.dumps({"cwd": str(outside)}))
    (projects_root / "-safe-project" / "session-123.jsonl").symlink_to(
        outside / "session-123.jsonl"
    )

    monkeypatch.setattr(claude_spawn.Path, "home", classmethod(lambda cls: tmp_path))
    with pytest.raises(ValueError, match="Invalid project folder"):
        claude_spawn._resolve_project_directory("-escaped-project", "session-123")
    with pytest.raises(ValueError, match="Invalid Claude transcript path"):
        claude_spawn._resolve_project_directory("-safe-project", "session-123")


def test_legacy_claude_bridge_uses_provider_spawn_and_kill(monkeypatch, tmp_path):
    from app.services.agent_bridge import spawn as provider_spawn
    from app.services.cc_bridge import spawn as claude_spawn

    calls = []

    def fake_run(args, capture_output=True, text=True, timeout=10):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="4321|%9|0.0\n", stderr="")

    monkeypatch.setattr(provider_spawn, "_session_name_for", lambda directory: "repo-abcd")
    monkeypatch.setattr(provider_spawn.subprocess, "run", fake_run)
    provider_spawn.get_spawned_sessions().clear()

    result = claude_spawn.spawn_session(
        directory=str(tmp_path), mode="worktree", worktree_name="feature-x"
    )

    assert result == {"tmux_target": "repo-abcd:0.0", "session_name": "repo-abcd"}
    assert calls[0][:10] == [
        "tmux", "new-session", "-d", "-s", "repo-abcd", "-c", str(tmp_path), "-P", "-F", provider_spawn._PANE_IDENTITY_FORMAT
    ]
    assert "--worktree feature-x" in calls[0][-1]
    assert claude_spawn.get_spawned_sessions()["repo-abcd"]["worktree_name"] == "feature-x"

    assert claude_spawn.kill_session("repo-abcd", cleanup_worktree=True) == {"killed": True}
    assert calls[1] == ["tmux", "kill-session", "-t", "repo-abcd"]
    assert calls[2] == [
        "git", "-C", str(tmp_path), "worktree", "remove", "feature-x", "--force"
    ]
    assert "repo-abcd" not in provider_spawn.get_spawned_sessions()


@pytest.mark.invariant
def test_legacy_claude_bridge_rejects_traversal_in_directory(tmp_path):
    from app.services.cc_bridge import spawn as claude_spawn

    with pytest.raises(ValueError, match="traversal"):
        claude_spawn.spawn_session(directory=str(tmp_path / ".."))


def test_bedrock_platform_injects_env_flags(monkeypatch, tmp_path):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    calls = []

    def fake_run(args, capture_output=True, text=True, timeout=10):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(spawn, "_session_name_for", lambda directory: "repo-abcd")
    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    spawn.get_spawned_sessions().clear()

    spawn.spawn_session(
        "claude-code",
        SpawnCommandOptions(
            directory=str(tmp_path),
            mode="plain",
            platform="bedrock",
            aws_region="us-east-1",
            aws_profile="bedrock-prod",
        ),
    )

    argv = calls[0]
    # Fixed prefix stays identical to the no-env command.
    assert argv[:7] == ["tmux", "new-session", "-d", "-s", "repo-abcd", "-c", str(tmp_path)]
    # Env flags are injected as -e KEY=VALUE pairs before the shell command.
    assert "-e" in argv
    assert "CLAUDE_CODE_USE_BEDROCK=1" in argv
    assert "AWS_REGION=us-east-1" in argv
    assert "AWS_PROFILE=bedrock-prod" in argv
    assert spawn.get_spawned_sessions()["repo-abcd"]["launch_metadata"] == {"platform": "bedrock"}


def test_codex_bedrock_platform_sets_config_override_and_aws_env(monkeypatch, tmp_path):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    calls = []

    def fake_run(args, capture_output=True, text=True, timeout=10):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(spawn, "_session_name_for", lambda directory: "repo-abcd")
    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    spawn.get_spawned_sessions().clear()

    spawn.spawn_session(
        "codex-cli",
        SpawnCommandOptions(
            directory=str(tmp_path),
            mode="plain",
            platform="bedrock",
            aws_region="us-east-2",
            aws_profile="codex-bedrock",
            model="gpt-5.5",
            bedrock_model="openai.gpt-5.5",
        ),
    )

    argv = calls[0]
    assert argv[:7] == ["tmux", "new-session", "-d", "-s", "repo-abcd", "-c", str(tmp_path)]
    assert "AWS_REGION=us-east-2" in argv
    assert "AWS_PROFILE=codex-bedrock" in argv
    assert "CLAUDE_CODE_USE_BEDROCK=1" not in argv
    assert "ANTHROPIC_MODEL=openai.gpt-5.5" not in argv

    command_parts = shlex.split(argv[-1])
    assert command_parts[:3] == ["codex", "--cd", str(tmp_path)]
    assert command_parts[command_parts.index("--config") + 1] == 'model_provider="amazon-bedrock"'
    assert command_parts[command_parts.index("--model") + 1] == "openai.gpt-5.5"
    assert spawn.get_spawned_sessions()["repo-abcd"]["launch_metadata"] == {
        "platform": "bedrock", "model": "openai.gpt-5.5",
    }


def test_codex_spawn_sets_reasoning_effort(monkeypatch, tmp_path):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    calls = []

    def fake_run(args, capture_output=True, text=True, timeout=10):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(spawn, "_session_name_for", lambda directory: "repo-abcd")
    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    spawn.get_spawned_sessions().clear()

    spawn.spawn_session(
        "codex-cli",
        SpawnCommandOptions(
            directory=str(tmp_path),
            mode="plain",
            reasoning_effort="xhigh",
        ),
    )

    command_parts = shlex.split(calls[0][-1])
    config_values = [
        command_parts[index + 1]
        for index, part in enumerate(command_parts)
        if part == "--config"
    ]
    assert 'model_reasoning_effort="xhigh"' in config_values


def test_codex_spawn_rejects_invalid_reasoning_effort(tmp_path):
    from app.services.providers import get_provider
    from app.services.providers.base import ProviderLaunchError, SpawnCommandOptions

    provider = get_provider("codex-cli")

    try:
        provider.build_spawn_command(
            SpawnCommandOptions(directory=str(tmp_path), reasoning_effort="minimal")
        )
    except ProviderLaunchError as exc:
        assert exc.block_code == "invalid_reasoning_effort"
    else:
        raise AssertionError("expected invalid Codex reasoning effort to be rejected")


def test_copilot_spawn_builds_cli_flags(monkeypatch, tmp_path):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    calls = []

    def fake_run(args, capture_output=True, text=True, timeout=10):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(spawn, "_session_name_for", lambda directory: "repo-abcd")
    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    spawn.get_spawned_sessions().clear()

    spawn.spawn_session(
        "copilot-cli",
        SpawnCommandOptions(
            directory=str(tmp_path),
            mode="resume",
            use_last=True,
            model="claude-sonnet-4.6",
            agent="planner",
            context_tier="long_context",
            reasoning_effort="high",
            plan=True,
            remote=True,
            allow_all=True,
            no_ask_user=True,
            prompt="Review the plan",
        ),
    )

    command_parts = shlex.split(calls[0][-1])
    assert command_parts[:3] == ["copilot", "-C", str(tmp_path)]
    assert "--continue" in command_parts
    assert command_parts[command_parts.index("--model") + 1] == "claude-sonnet-4.6"
    assert command_parts[command_parts.index("--agent") + 1] == "planner"
    assert command_parts[command_parts.index("--context") + 1] == "long_context"
    assert command_parts[command_parts.index("--effort") + 1] == "high"
    assert "--plan" in command_parts
    assert "--remote" in command_parts
    assert "--allow-all" in command_parts
    assert "--no-ask-user" in command_parts
    assert command_parts[command_parts.index("-i") + 1] == "Review the plan"


def _opencode_spawn_fixture(monkeypatch):
    from app.services import opencode_version
    from app.services.agent_bridge import spawn

    calls = []

    def fake_run(args, capture_output=True, text=True, timeout=10):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="4242\n", stderr="")

    monkeypatch.setattr(spawn, "_session_name_for", lambda directory: "repo-abcd")
    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    trusted = opencode_version.BinaryIdentity("/opt/trusted/bin/opencode", 1, 2, 3, 4)
    monkeypatch.setattr(opencode_version, "opencode_version_gate", lambda: opencode_version.VersionGate("ok", "2.2.7", None, trusted))
    spawn.get_spawned_sessions().clear()
    return spawn, calls


def _tmux_env(args):
    env = {}
    for flag, value in zip(args, args[1:]):
        if flag == "-e":
            key, _, val = value.partition("=")
            env[key] = val
    return env


@pytest.mark.invariant
def test_opencode_spawn_builds_the_v2_member_command_and_env(monkeypatch, tmp_path):
    import json

    from app.services.providers.base import SpawnCommandOptions

    spawn, calls = _opencode_spawn_fixture(monkeypatch)
    result = spawn.spawn_session(
        "opencode-cli",
        SpawnCommandOptions(
            directory=str(tmp_path),
            mode="resume",
            session_id="ses_e2e111c0dffe5XAqhRWBFFBZDf",
            model="anthropic/claude-sonnet-4.6#high",
            agent="planner",
            skip_permissions=True,
            prompt="Review the plan",
        ),
        extra_env={"SYNTH_CITY_TEAM_SLOT_ID": "7"},
    )

    # The exact v2 contract (#729 spec): the probed binary, standalone, exact session, --auto.
    assert shlex.split(calls[0][-1]) == [
        "/opt/trusted/bin/opencode", str(tmp_path), "--standalone",
        "--session", "ses_e2e111c0dffe5XAqhRWBFFBZDf", "--auto", "--prompt", "Review the plan",
    ]
    env = _tmux_env(calls[0])
    assert env["SYNTH_CITY_TEAM_SLOT_ID"] == "7"
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"]) == {
        "model": "anthropic/claude-sonnet-4.6#high",
        "default_agent": "planner",
        "update": "disable",
        "enabled_providers": ["anthropic"],
        "permissions": [{"action": "question", "resource": "*", "effect": "deny"}],
    }
    assert result["session_id"] == "ses_e2e111c0dffe5XAqhRWBFFBZDf"
    assert spawn.get_spawned_sessions()["repo-abcd"]["launch_metadata"] == {
        "model": "anthropic/claude-sonnet-4.6#high",
    }


@pytest.mark.invariant
def test_opencode_plain_spawn_chooses_an_exact_session_id(monkeypatch, tmp_path):
    import json
    import re

    from app.services.providers.base import SpawnCommandOptions

    spawn, calls = _opencode_spawn_fixture(monkeypatch)
    result = spawn.spawn_session("opencode-cli", SpawnCommandOptions(directory=str(tmp_path)))

    parts = shlex.split(calls[0][-1])
    assert parts[:3] == ["/opt/trusted/bin/opencode", str(tmp_path), "--standalone"]
    assert parts[3] == "--session" and re.fullmatch(r"ses_[0-9A-Za-z]{26}", parts[4])
    assert len(parts) == 5
    assert result["session_id"] == parts[4]
    assert json.loads(_tmux_env(calls[0])["OPENCODE_CONFIG_CONTENT"]) == {
        "update": "disable", "disabled_providers": ["opencode"],
        "permissions": [{"action": "question", "resource": "*", "effect": "deny"}],
    }


@pytest.mark.invariant
@pytest.mark.parametrize("options,code", [
    ({"reasoning_effort": "high"}, "reasoning_effort_unsupported"),
    ({"mode": "resume", "use_last": True}, "opencode_continue_unsupported"),
    ({"use_last": True}, "opencode_continue_unsupported"),
])
def test_opencode_spawn_refuses_unsupported_options_with_a_block_code(tmp_path, options, code):
    from app.services.providers import get_provider
    from app.services.providers.base import ProviderLaunchError, SpawnCommandOptions

    with pytest.raises(ProviderLaunchError) as raised:
        get_provider("opencode-cli").build_spawn_command(SpawnCommandOptions(directory=str(tmp_path), **options))
    assert raised.value.block_code == code


@pytest.mark.invariant
@pytest.mark.parametrize("options,message", [
    ({"dangerously_bypass_approvals_and_sandbox": True}, "does not support permission bypass"),
    ({"mode": "resume"}, "session_id is required"),
    ({"mode": "resume", "session_id": "0b5b3c1e-4c1d-4b6f-9f0e-0d4d6d1f2a3b"}, "must start with ses"),
    ({"session_id": "deck-slot-29"}, "must start with ses"),
    ({"mode": "fork", "session_id": "ses_abc"}, "Unsupported OpenCode CLI mode"),
    ({"model": "claude-sonnet-4.6"}, "provider/model"),
    ({"agent": "two words"}, "agent"),
    ({"platform": "bedrock", "model": "anthropic/claude-sonnet-4.6"}, "amazon-bedrock/"),
    ({"platform": "bedrock"}, "amazon-bedrock/"),
])
def test_opencode_spawn_rejects_invalid_options(tmp_path, options, message):
    from app.services.providers import get_provider
    from app.services.providers.base import SpawnCommandOptions

    with pytest.raises(ValueError, match=message):
        get_provider("opencode-cli").build_spawn_command(SpawnCommandOptions(directory=str(tmp_path), **options))


def test_opencode_bedrock_member_allows_only_the_bedrock_provider(tmp_path):
    import json

    from app.services.providers import get_provider
    from app.services.providers.base import SpawnCommandOptions

    options = SpawnCommandOptions(
        directory=str(tmp_path), platform="bedrock", aws_region="us-east-1",
        model="amazon-bedrock/anthropic.claude-sonnet-4-6-v1:0", session_id="ses_abc",
    )
    provider = get_provider("opencode-cli")
    assert provider.build_spawn_command(options) == ["opencode", str(tmp_path), "--standalone", "--session", "ses_abc"]
    assert json.loads(provider.build_spawn_env(options)["OPENCODE_CONFIG_CONTENT"])["enabled_providers"] == ["amazon-bedrock"]


def test_other_providers_add_no_spawn_env(tmp_path):
    from app.services.providers import get_provider
    from app.services.providers.base import SpawnCommandOptions

    for provider_id in ("claude-code", "codex-cli", "copilot-cli", "muse-cli", "pi-cli"):
        assert get_provider(provider_id).build_spawn_env(SpawnCommandOptions(directory=str(tmp_path))) == {}


def test_anthropic_platform_adds_no_env_flags(monkeypatch, tmp_path):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    calls = []

    def fake_run(args, capture_output=True, text=True, timeout=10):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(spawn, "_session_name_for", lambda directory: "repo-abcd")
    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    spawn.get_spawned_sessions().clear()

    spawn.spawn_session(
        "claude-code",
        SpawnCommandOptions(directory=str(tmp_path), mode="plain"),
    )

    argv = calls[0]
    assert "-e" not in argv
    assert argv[:10] == [
        "tmux",
        "new-session",
        "-d",
        "-s",
        "repo-abcd",
        "-c",
        str(tmp_path),
        "-P",
        "-F",
        spawn._PANE_IDENTITY_FORMAT,
    ]
    assert len(argv) == 11
    assert spawn.get_spawned_sessions()["repo-abcd"]["launch_metadata"] == {"platform": "anthropic"}


def test_spawn_session_returns_the_pane_pid(monkeypatch, tmp_path):
    """The binding writer keys on this; a None pid means the pane never binds."""
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    def fake_run(args, capture_output=True, text=True, timeout=10):
        return SimpleNamespace(returncode=0, stdout="49769|%9|1.1\n", stderr="")

    monkeypatch.setattr(spawn, "_session_name_for", lambda directory: "repo-abcd")
    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    spawn.get_spawned_sessions().clear()

    result = spawn.spawn_session(
        "claude-code",
        SpawnCommandOptions(directory=str(tmp_path), mode="plain"),
    )
    assert result["pane_pid"] == 49769
    assert result["tmux_target"] == "repo-abcd:1.1"
    assert "tools_on_launch_path" not in result


@pytest.mark.parametrize(("stderr", "status"), [
    ("agent-tmux: launch-tools=present\n", True),
    ("agent-tmux: launch-tools=missing\n", False),
    ("", None),
    ("agent-tmux: launch-tools=unexpected\n", None),
    ("agent-tmux: launch-tools=present\nagent-tmux: launch-tools=missing\n", None),
    ("diagnostic contained agent-tmux: launch-tools=missing\n", None),
])
def test_team_launch_reads_the_wrapper_check_without_changing_path(monkeypatch, tmp_path, stderr, status):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    def fake_run(args, **kwargs):
        assert args[args.index("-F") + 1] == spawn._PANE_IDENTITY_FORMAT
        assert not any(arg.startswith("PATH=") for arg in args)
        return SimpleNamespace(returncode=0, stdout="49769|%9|0.0\n", stderr=stderr)

    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    result = spawn.spawn_session(
        "codex-cli", SpawnCommandOptions(directory=str(tmp_path), mode="plain"),
        extra_env={"SYNTH_CITY_TEAM_SLOT_ID": "7"}, workspace_trust_prepared=False,
    )
    assert result["pane_pid"] == 49769
    assert result["tools_on_launch_path"] is status
    assert "agent-tmux:" not in str(result)


def test_spawn_session_pane_pid_is_none_when_tmux_prints_nothing(monkeypatch, tmp_path):
    """Every other test stubs an empty stdout, which must not raise."""
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    def fake_run(args, capture_output=True, text=True, timeout=10):
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(spawn, "_session_name_for", lambda directory: "repo-abcd")
    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    spawn.get_spawned_sessions().clear()

    result = spawn.spawn_session(
        "claude-code",
        SpawnCommandOptions(directory=str(tmp_path), mode="plain"),
    )
    assert result["pane_pid"] is None


@pytest.mark.invariant
def test_spawn_session_accepts_controlled_extra_env(monkeypatch, tmp_path):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    calls = []

    def fake_run(args, capture_output=True, text=True, timeout=10):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(spawn, "_session_name_for", lambda directory: "repo-abcd")
    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    monkeypatch.setattr(spawn, "prepare_workspace_trust", lambda *args: False)
    spawn.get_spawned_sessions().clear()

    spawn.spawn_session(
        "codex-cli",
        SpawnCommandOptions(directory=str(tmp_path), mode="plain"),
        extra_env={"SYNTH_CITY_TEAM_SLOT_ID": "7"},
    )

    assert "SYNTH_CITY_TEAM_SLOT_ID=7" in calls[0]


@pytest.mark.invariant
def test_claude_spawn_session_accepts_controlled_extra_env(monkeypatch, tmp_path):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    calls = []

    def fake_run(args, capture_output=True, text=True, timeout=10):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(spawn, "_session_name_for", lambda directory: "repo-abcd")
    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    monkeypatch.setattr(spawn, "prepare_workspace_trust", lambda *args: False)
    spawn.get_spawned_sessions().clear()

    spawn.spawn_session(
        "claude-code",
        SpawnCommandOptions(directory=str(tmp_path), mode="plain"),
        extra_env={"SYNTH_CITY_TEAM_SLOT_ID": "7"},
    )

    assert "SYNTH_CITY_TEAM_SLOT_ID=7" in calls[0]


@pytest.mark.invariant
def test_spawn_session_rejects_invalid_extra_env_names(monkeypatch, tmp_path):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    monkeypatch.setattr(spawn, "_session_name_for", lambda directory: "repo-abcd")

    try:
        spawn.spawn_session(
            "codex-cli",
            SpawnCommandOptions(directory=str(tmp_path), mode="plain"),
            extra_env={"bad-name": "7"},
        )
    except ValueError as exc:
        assert "Invalid environment variable name" in str(exc)
    else:
        raise AssertionError("Expected invalid env name to be rejected")


@pytest.mark.invariant
def test_team_trust_is_prepared_before_tmux_spawn(monkeypatch, tmp_path):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions
    calls = []
    def trust(provider, directory):
        calls.append(("trust", provider, directory))
        return True
    def run(args, **kwargs):
        calls.append(("spawn", args))
        return SimpleNamespace(returncode=0, stdout="123\n", stderr="")
    monkeypatch.setattr(spawn, "prepare_workspace_trust", trust)
    monkeypatch.setattr(spawn.subprocess, "run", run)
    result = spawn.spawn_session("claude-code", SpawnCommandOptions(directory=str(tmp_path)),
                                 extra_env={"SYNTH_CITY_TEAM_SLOT_ID": "7"})
    assert calls[0] == ("trust", "claude-code", str(tmp_path))
    assert calls[1][1][:2] == ["tmux", "new-session"]
    assert result["workspace_trust_changed"] is True


@pytest.mark.invariant
def test_trust_refusal_stops_team_spawn(monkeypatch, tmp_path):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions
    calls = []
    def trust(*args):
        raise ValueError("Workspace trust could not be prepared")
    monkeypatch.setattr(spawn, "prepare_workspace_trust", trust)
    monkeypatch.setattr(spawn.subprocess, "run", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(ValueError, match="Workspace trust"):
        spawn.spawn_session("codex-cli", SpawnCommandOptions(directory=str(tmp_path)),
                            extra_env={"SYNTH_CITY_TEAM_SLOT_ID": "7"})
    assert calls == []


@pytest.mark.invariant
def test_non_team_spawn_does_not_change_workspace_trust(monkeypatch, tmp_path):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions
    monkeypatch.setattr(spawn, "prepare_workspace_trust", lambda *args: pytest.fail("non-team trust mutation"))
    monkeypatch.setattr(spawn.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
        returncode=0, stdout="123\n", stderr=""))
    result = spawn.spawn_session("codex-cli", SpawnCommandOptions(directory=str(tmp_path)))
    assert result["workspace_trust_changed"] is False


@pytest.mark.invariant
def test_failed_spawn_reports_completed_trust_change(monkeypatch, tmp_path):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions
    monkeypatch.setattr(spawn, "prepare_workspace_trust", lambda *args: True)
    monkeypatch.setattr(spawn.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
        returncode=1, stdout="", stderr="fixture failure"))
    with pytest.raises(ValueError) as error:
        spawn.spawn_session("codex-cli", SpawnCommandOptions(directory=str(tmp_path)),
                            extra_env={"SYNTH_CITY_TEAM_SLOT_ID": "7"})
    assert error.value.workspace_trust_changed is True


@pytest.mark.invariant
@pytest.mark.parametrize("state", ["unsupported", "unknown"])
def test_opencode_spawn_refuses_below_2_before_tmux(monkeypatch, tmp_path, state):
    from app.services import opencode_version
    from app.services.agent_bridge import spawn
    from app.services.providers.base import ProviderLaunchError, SpawnCommandOptions

    calls = []
    monkeypatch.setattr(spawn.subprocess, "run", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(
        opencode_version,
        "opencode_version_gate",
        lambda: opencode_version.VersionGate(state, "1.17.11" if state == "unsupported" else None, "fixture"),
    )
    with pytest.raises(ProviderLaunchError) as raised:
        spawn.spawn_session("opencode-cli", SpawnCommandOptions(directory=str(tmp_path)))
    assert raised.value.block_code == opencode_version.BLOCK_CODE
    assert opencode_version.REASON_REQUIRED in str(raised.value)
    assert calls == []  # no tmux command ran


def test_bridge_new_session_returns_the_opencode_block_code(monkeypatch, tmp_path):
    from fastapi import HTTPException

    from app.api.v1.agent_bridge import router
    from app.services import opencode_version
    from app.services.providers.base import ProviderLaunchError

    def refused(*_args, **_kwargs):
        raise ProviderLaunchError(f"{opencode_version.BLOCK_CODE}: {opencode_version.REASON_REQUIRED}", opencode_version.BLOCK_CODE)

    monkeypatch.setattr(router, "spawn_session", refused)
    with pytest.raises(HTTPException) as raised:
        router.spawn_session_endpoint(router.SpawnRequest(provider="opencode-cli", directory=str(tmp_path)), principal=None)
    assert raised.value.status_code == 400
    assert raised.value.detail["block_code"] == opencode_version.BLOCK_CODE


@pytest.mark.invariant
def test_bridge_new_session_returns_the_opencode_continue_block_code(tmp_path):
    from fastapi import HTTPException

    from app.api.v1.agent_bridge import router

    with pytest.raises(HTTPException) as raised:
        router.spawn_session_endpoint(
            router.SpawnRequest(provider="opencode-cli", directory=str(tmp_path), mode="resume", use_last=True),
            principal=None,
        )
    assert raised.value.status_code == 400
    assert raised.value.detail["block_code"] == "opencode_continue_unsupported"


@pytest.mark.parametrize("name", ["synth-supervisor-1-2", "caps-NAME", "semi;colon", "a" * 65, ""])
def test_ordinary_spawn_rejects_reserved_or_invalid_session_names(monkeypatch, tmp_path, name):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    def unexpected(*args, **kwargs):
        pytest.fail("An invalid name reached tmux")

    monkeypatch.setattr(spawn.subprocess, "run", unexpected)
    with pytest.raises(ValueError):
        spawn.spawn_session("codex-cli", SpawnCommandOptions(directory=str(tmp_path), mode="plain"),
                            session_name=name)


@pytest.mark.parametrize("installed", [False, True])
def test_codex_supervisor_forwards_session_name_to_the_mail_entry(tmp_path, monkeypatch, installed):
    from app.services.agent_bridge import spawn
    from app.services.agent_mail_install_service import MCP_SERVER_NAME
    from app.services.providers.base import SpawnCommandOptions

    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="123|%4|0.0\n", stderr="")

    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    spawn.spawn_session("codex-cli", SpawnCommandOptions(directory=str(tmp_path)),
                        session_name="synth-supervisor-1-2", supervisor=True,
                        extra_env={"SYNTH_CITY_SUPERVISOR_SESSION_ID": "2"})
    [tmux_argv] = calls
    codex_argv = shlex.split(tmux_argv[-1])
    override = tomllib.loads(codex_argv[codex_argv.index("--config") + 1])["mcp_servers"][MCP_SERVER_NAME]
    # Both previous configurations use the same registered Mail server. The
    # per-launch value applies equally to a new entry and a preexisting one.
    original = {"command": "python", "args": ["agent_mail_server.py"]}
    if installed:
        original["env_vars"] = ["OTHER_FIXTURE"]
    pane_env = dict(arg.split("=", 1) for arg in tmux_argv if arg.startswith("SYNTH_CITY_SUPERVISOR_SESSION_ID="))
    effective = {**original, **override}
    passed_to_mcp = {name: pane_env[name] for name in effective["env_vars"] if name in pane_env}
    assert passed_to_mcp == {"SYNTH_CITY_SUPERVISOR_SESSION_ID": "2"}
    assert override == {"env_vars": ["SYNTH_CITY_SUPERVISOR_SESSION_ID"]}
    assert original.get("env_vars") == (["OTHER_FIXTURE"] if installed else None)


_TEAM_MAIL_FIXTURE_ENV = {
    "SYNTH_CITY_TEAM_PRESET_ID": "12",
    "SYNTH_CITY_TEAM_SLOT_ID": "34",
    "SYNTH_CITY_TEAM_SLOT_NAME": "Fixture builder",
    "UNRELATED_FIXTURE_ENV": "fixture",
}


@pytest.mark.invariant
@pytest.mark.parametrize("signin_on", [False, True], ids=["sign-in-off", "sign-in-on"])
@pytest.mark.parametrize(("provider", "extra_env", "complete_team"), [
    pytest.param("codex-cli", _TEAM_MAIL_FIXTURE_ENV, True, id="codex-team"),
    pytest.param("codex-cli", {"SYNTH_CITY_TEAM_SLOT_ID": "34"}, False, id="codex-slot-only"),
    pytest.param("codex-cli", {"SYNTH_CITY_TEAM_PRESET_ID": "12"}, False, id="codex-preset-only"),
    pytest.param("codex-cli", None, False, id="codex-ordinary"),
    pytest.param("copilot-cli", _TEAM_MAIL_FIXTURE_ENV, True, id="copilot-unchanged"),
    pytest.param("muse-cli", _TEAM_MAIL_FIXTURE_ENV, True, id="muse-team"),
    pytest.param("muse-cli", {"SYNTH_CITY_TEAM_PRESET_ID": "12"}, False, id="muse-preset-only"),
    pytest.param("muse-cli", None, False, id="muse-ordinary"),
    pytest.param("claude-code", _TEAM_MAIL_FIXTURE_ENV, True, id="another-provider"),
])
def test_team_mail_inheritance(tmp_path, monkeypatch, provider, extra_env, complete_team, signin_on):
    from app.config import settings
    from app.services.agent_bridge import spawn
    from app.services.agent_mail_install_service import MCP_SERVER_NAME
    from app.services.providers.base import SpawnCommandOptions
    from app.services.user_sessions import signin_enabled

    monkeypatch.setattr(settings, "github_oauth_client_id", "synthetic-client" if signin_on else "")
    monkeypatch.setattr(settings, "github_oauth_client_secret", "synthetic-secret")
    monkeypatch.setattr(settings, "operator_token", "synthetic-operator")
    monkeypatch.setattr(settings, "synth_city_public_url", "https://fixture.invalid")
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    assert signin_enabled() is signin_on
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="123|%4|0.0\n", stderr="")

    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    spawn.spawn_session(provider, SpawnCommandOptions(directory=str(tmp_path)),
                        extra_env=extra_env, workspace_trust_prepared=False)
    [tmux_argv] = calls
    command = shlex.split(tmux_argv[-1])
    pane_env = _tmux_env(tmux_argv)
    # The original pane environment is still available to the hooks.
    for key, value in (extra_env or {}).items():
        assert pane_env[key] == value
    forwards = complete_team and signin_on
    overrides = [part for part in command if part.startswith(f"mcp_servers.{MCP_SERVER_NAME}.env_vars=")]
    if provider == "codex-cli" and forwards:
        assert len(overrides) == 1
        override = tomllib.loads(overrides[0])["mcp_servers"][MCP_SERVER_NAME]
        passed_to_mcp = {name: pane_env[name] for name in override["env_vars"] if name in pane_env}
        assert passed_to_mcp == {"SYNTH_CITY_TEAM_PRESET_ID": "12", "SYNTH_CITY_TEAM_SLOT_ID": "34"}
        assert override == {"env_vars": ["SYNTH_CITY_TEAM_PRESET_ID", "SYNTH_CITY_TEAM_SLOT_ID"]}
    else:
        assert overrides == []

    if provider == "muse-cli":
        assert pane_env["SYNTH_CITY_MAIL_TEAM_PRESET_ID"] == ("12" if forwards else "")
        assert pane_env["SYNTH_CITY_MAIL_TEAM_SLOT_ID"] == ("34" if forwards else "")
    else:
        assert "SYNTH_CITY_MAIL_TEAM_PRESET_ID" not in pane_env
        assert "SYNTH_CITY_MAIL_TEAM_SLOT_ID" not in pane_env


def test_ordinary_codex_launch_does_not_override_mail_inheritance(tmp_path, monkeypatch):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    spawn.spawn_session("codex-cli", SpawnCommandOptions(directory=str(tmp_path)), session_name="ordinary-fixture",
                        extra_env={"SYNTH_TEST_MAIL_MARKER": "fixture"})
    [tmux_argv] = calls
    assert "env_vars" not in tmux_argv[-1]


def test_managed_launch_without_an_environment_does_not_override_mail(tmp_path, monkeypatch):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="123|%4|0.0\n", stderr="")

    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    spawn.spawn_session("codex-cli", SpawnCommandOptions(directory=str(tmp_path)),
                        session_name="synth-supervisor-1-2", supervisor=True)
    [tmux_argv] = calls
    assert "env_vars" not in tmux_argv[-1]


def _replace_codex_forwarding_condition(monkeypatch, replacement, *,
                                        condition='if supervisor and provider.id == "codex-cli" and extra_env:'):
    from app.services.agent_bridge import spawn

    original = spawn.spawn_session
    source = getsource(original)
    if source.count(condition) != 1:
        raise RuntimeError("could not isolate the Codex Mail forwarding probe")
    variant = dict(vars(spawn))
    exec(compile(source.replace(condition, replacement, 1), getsourcefile(original), "exec"), variant)
    monkeypatch.setattr(spawn, "spawn_session", variant["spawn_session"])


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="An ordinary Codex launch must not override Mail inheritance.")
def test_codex_mail_invariant_detects_removed_managed_launch_guard(tmp_path, monkeypatch):
    _replace_codex_forwarding_condition(monkeypatch, 'if provider.id == "codex-cli" and extra_env:')
    test_ordinary_codex_launch_does_not_override_mail_inheritance(tmp_path, monkeypatch)


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Mail inheritance requires a supplied pane session ID.")
def test_codex_mail_invariant_detects_removed_environment_presence_guard(tmp_path, monkeypatch):
    _replace_codex_forwarding_condition(monkeypatch, 'if supervisor and provider.id == "codex-cli":')
    test_managed_launch_without_an_environment_does_not_override_mail(tmp_path, monkeypatch)


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Team Mail requires sign-in, complete context and provider-specific forwarding.")
@pytest.mark.parametrize(("condition", "replacement", "provider", "extra_env", "complete_team", "signin_on"), [
    pytest.param('elif not supervisor and provider.id in {"codex-cli", "muse-cli"}:',
                 'elif not supervisor:', "copilot-cli", _TEAM_MAIL_FIXTURE_ENV, True, True, id="provider-guard"),
    pytest.param('mail_team_context = signin_enabled() and all(team_env.get(name) for name in TEAM_MAIL_ENV_NAMES)',
                 'mail_team_context = signin_enabled()', "codex-cli", {"SYNTH_CITY_TEAM_SLOT_ID": "34"},
                 False, True, id="complete-context-guard"),
    pytest.param('mail_team_context = signin_enabled() and all(team_env.get(name) for name in TEAM_MAIL_ENV_NAMES)',
                 'mail_team_context = all(team_env.get(name) for name in TEAM_MAIL_ENV_NAMES)',
                 "codex-cli", _TEAM_MAIL_FIXTURE_ENV, True, False, id="codex-signin-guard"),
    pytest.param('mail_team_context = signin_enabled() and all(team_env.get(name) for name in TEAM_MAIL_ENV_NAMES)',
                 'mail_team_context = all(team_env.get(name) for name in TEAM_MAIL_ENV_NAMES)',
                 "muse-cli", _TEAM_MAIL_FIXTURE_ENV, True, False, id="muse-signin-guard"),
    pytest.param('if provider.id == "codex-cli":', 'if True:',
                 "muse-cli", _TEAM_MAIL_FIXTURE_ENV, True, True, id="codex-provider-selection"),
    pytest.param('command[1:1] = ["--config", f"mcp_servers.{MCP_SERVER_NAME}.env_vars={json.dumps(TEAM_MAIL_ENV_NAMES)}"]',
                 'pass', "codex-cli", _TEAM_MAIL_FIXTURE_ENV, True, True, id="codex-forwarding-removed"),
    pytest.param('team_env.get(name, "") if mail_team_context else ""', '""',
                 "muse-cli", _TEAM_MAIL_FIXTURE_ENV, True, True, id="alias-forwarding-removed"),
])
def test_codex_team_mail_invariant_detects_removed_forwarding(tmp_path, monkeypatch, condition, replacement,
                                                             provider, extra_env, complete_team, signin_on):
    _replace_codex_forwarding_condition(monkeypatch, replacement, condition=condition)
    test_team_mail_inheritance(tmp_path, monkeypatch, provider, extra_env, complete_team, signin_on)


@pytest.mark.parametrize("extra_env", [
    {"UNRECOGNIZED": "fixture"},
    {**_TEAM_MAIL_FIXTURE_ENV, "SYNTH_CITY_SUPERVISOR_SESSION_ID": "56"},
])
def test_supervisor_spawn_only_accepts_a_session_id_in_extra_env(tmp_path, monkeypatch, extra_env):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    options = SpawnCommandOptions(directory=str(tmp_path), mode="plain")

    def unexpected(*args, **kwargs):
        pytest.fail("Invalid Supervisor launch environment reached tmux")

    monkeypatch.setattr(spawn.subprocess, "run", unexpected)
    with pytest.raises(ValueError, match="only a session ID"):
        spawn.spawn_session("codex-cli", options, session_name="synth-supervisor-1-2", supervisor=True,
                            extra_env=extra_env)


@pytest.mark.parametrize(
    ("name", "provider_id", "mode"),
    [
        pytest.param(None, "codex-cli", "plain", id="explicit-name-required"),
        pytest.param("synth-supervisor-7-8", "fixture-provider", "plain", id="provider-restricted"),
        pytest.param("synth-supervisor-7-8", "codex-cli", "worktree", id="plain-mode-required"),
    ],
)
def test_managed_spawn_rejects_each_invalid_shape_before_tmux(monkeypatch, tmp_path, name, provider_id, mode):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    provider = SimpleNamespace(
        id=provider_id, display_name="Fixture",
        build_spawn_command=lambda _: ["synthetic-harness"], build_spawn_env=lambda _: {},
    )
    monkeypatch.setattr(spawn, "get_provider", lambda _: provider)
    # Exercise the explicit-name check independently of the prefix check.
    monkeypatch.setattr(spawn, "_session_name_for", lambda _: "synth-supervisor-7-8")

    def unexpected(*args, **kwargs):
        pytest.fail("An invalid managed launch reached tmux")

    monkeypatch.setattr(spawn.subprocess, "run", unexpected)
    options = SpawnCommandOptions(directory=str(tmp_path), mode=mode)
    with pytest.raises(ValueError, match="requires an explicit name and a supported plain launch"):
        spawn.spawn_session(provider_id, options, session_name=name, supervisor=True)


def test_managed_kill_uses_an_exact_name(monkeypatch):
    from app.services.agent_bridge import spawn

    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    assert spawn.kill_session("synth-supervisor-7-8", supervisor=True) == {"killed": True}
    assert calls == [["tmux", "--supervisor-server", "kill-session", "-t", "=synth-supervisor-7-8"]]


def test_managed_kill_refuses_a_name_outside_its_namespace(monkeypatch):
    from app.services.agent_bridge import spawn

    def unexpected(*args, **kwargs):
        pytest.fail("A non-Supervisor name reached tmux")

    monkeypatch.setattr(spawn.subprocess, "run", unexpected)
    with pytest.raises(ValueError, match="managed Supervisor name is required"):
        spawn.kill_session("ordinary-fixture", supervisor=True)


@pytest.mark.invariant
@pytest.mark.parametrize("namespace", ["agent-bridge", "cc-bridge"])
@pytest.mark.parametrize("signin_on", [False, True], ids=["sign-in-off", "sign-in-on"])
def test_legacy_spawn_uses_an_unreserved_name_for_a_prefixed_workspace(monkeypatch, tmp_path, namespace, signin_on):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.v1.agent_bridge import router as agent_bridge
    from app.api.v1.cc_bridge import router as cc_bridge
    from app.api.v1.deps import route_mail_session
    from app.config import settings
    from app.services.agent_bridge import spawn
    from app.services.supervisor_sessions.tmux import SUPERVISOR_SESSION_PREFIX
    from app.services.user_sessions import signin_enabled

    monkeypatch.setattr(settings, "github_oauth_client_id", "synthetic-client" if signin_on else "")
    monkeypatch.setattr(settings, "github_oauth_client_secret", "synthetic-secret")
    monkeypatch.setattr(settings, "operator_token", "synthetic-operator")
    monkeypatch.setattr(settings, "synth_city_public_url", "https://fixture.invalid")
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    assert signin_enabled() is signin_on
    directory = tmp_path / "synth-supervisor-fixture"
    directory.mkdir()
    provider = SimpleNamespace(
        id="claude-code", display_name="Fixture",
        build_spawn_command=lambda _: ["synthetic-harness"], build_spawn_env=lambda _: {},
    )
    monkeypatch.setattr(agent_bridge, "get_provider", lambda _: provider)
    monkeypatch.setattr(spawn, "get_provider", lambda _: provider)
    monkeypatch.setattr(spawn, "_spawned_sessions", {})
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="123|%7|0.0", stderr="")

    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    app = FastAPI()
    router = agent_bridge.router if namespace == "agent-bridge" else cc_bridge.router
    app.include_router(router, prefix=f"/{namespace}")
    app.dependency_overrides[route_mail_session] = lambda: None
    with TestClient(app) as client:
        response = client.post(f"/{namespace}/sessions", json={"directory": str(directory), "mode": "plain"})

    assert response.status_code == 200
    name = response.json()["session_name"]
    assert not name.startswith(SUPERVISOR_SESSION_PREFIX)
    assert response.json()["tmux_target"] == f"{name}:0.0"
    [argv] = calls
    assert argv[:7] == ["tmux", "new-session", "-d", "-s", name, "-c", str(directory)]


@pytest.mark.parametrize("outcome, uncertain", [("timeout", True), ("refused", False), ("missing", False)])
def test_only_a_tmux_timeout_is_uncertain_and_names_its_session(monkeypatch, tmp_path, outcome, uncertain):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    names = []

    def fake_run(args, **kwargs):
        names.append(args[args.index("-s") + 1])
        if outcome == "timeout":
            raise spawn.subprocess.TimeoutExpired(args, kwargs["timeout"])
        if outcome == "missing":
            raise FileNotFoundError("tmux")
        return SimpleNamespace(returncode=1, stdout="", stderr="no space for a new pane")

    monkeypatch.setattr(spawn.subprocess, "run", fake_run)
    with pytest.raises(spawn.SpawnSessionError) as caught:
        spawn.spawn_session("claude-code", SpawnCommandOptions(directory=str(tmp_path)))
    assert caught.value.outcome_uncertain is uncertain
    assert caught.value.session_name == (names[0] if uncertain else None)
