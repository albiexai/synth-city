from datetime import UTC, datetime

import pytest

from app.config import settings
from app.services.installation.checks import secrets_env
from app.services.installation.engine import CheckContext, run_checks
from app.services.installation.layout import InstallationLayout, LayoutResult


SECRET = "synthetic-token-long-enough"


@pytest.fixture
def context(tmp_path, monkeypatch):
    layout = InstallationLayout(
        mode="dedicated", controller_user="controller", agent_user="agent", shared_group="operators",
        install_root=tmp_path, state_dir=tmp_path, work_root=tmp_path,
        controller_unit=None, tmux_unit=None, tmux_command=["/fixture/bin/tmux"], wsl=False,
    )
    monkeypatch.setattr(settings, "test_instance", False)
    monkeypatch.setattr(settings, "operator_token", SECRET)
    monkeypatch.setattr(settings, "github_token", "")
    monkeypatch.setattr(secrets_env, "_controller_environment", lambda: {})
    return CheckContext(LayoutResult(layout, "file", None, []), settings, datetime.now(UTC), None, True)


def tmux_env(monkeypatch, *, global_vars="", sessions=None):
    sessions = {"s1": "", "s2": ""} if sessions is None else sessions
    calls = []

    async def read(context, *argv):
        calls.append(argv)
        if argv == ("show-environment", "-gs"):
            return global_vars
        if argv == ("list-sessions", "-F", "#{session_id}\t#{session_name}"):
            return "".join(f"${index}\t{name}\n" for index, name in enumerate(sessions, 1))
        if argv[:3] == ("show-environment", "-s", "-t"):
            return list(sessions.values())[int(argv[3][1:]) - 1]
        pytest.fail(f"Unexpected synthetic read: {argv[:2]}")

    monkeypatch.setattr(secrets_env, "read_tmux", read)
    return calls


async def results(context):
    return await run_checks(context, ids={"secrets.env_credentials"})


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_env_check_unknown_without_tmux(context, monkeypatch, partial):
    if partial:
        tmux_env(monkeypatch, sessions={"s1": "", "s2": None})
    else:
        async def missing(*argv):
            return None

        monkeypatch.setattr(secrets_env, "read_tmux", missing)
    [result] = await results(context)
    assert (result.state, result.severity) == ("unknown", "required")


@pytest.mark.asyncio
async def test_env_check_matches_secret_value_in_one_session(context, monkeypatch, caplog):
    calls = tmux_env(monkeypatch, sessions={"s1": "", "s2": f'FOO="{SECRET}"; export FOO;\n'})
    [result] = await results(context)

    assert result.state == "fail"
    assert result.subject == "tmux:s2"
    assert result.evidence["variables"] == "FOO"
    assert result.fix.kind == "command"
    assert "/fixture/bin/tmux set-environment -u -t =s2 FOO" in result.fix.text
    assert "rotate" in result.fix.text.lower()
    assert SECRET not in result.model_dump_json()
    assert SECRET not in caplog.text
    assert ("show-environment", "-s", "-t", "$1") in calls
    assert ("show-environment", "-gs") in calls


def test_known_name_with_other_value_is_hit():
    assert secrets_env.env_credential_hits({"tmux:global": {"GH_TOKEN": "synthetic"}}, [SECRET]) == [
        ("tmux:global", "GH_TOKEN"),
    ]


def test_short_secret_not_value_matched():
    short = "short-secret-15"
    assert len(short) == 15
    assert secrets_env.env_credential_hits({"controller": {"FOO": short, "GH_TOKEN": ""}}, [short]) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("layout_errors", [[], ["layout: unreadable"]])
async def test_env_check_skipped_on_test_instance(context, monkeypatch, layout_errors):
    monkeypatch.setattr(settings, "test_instance", True)
    context.layout = context.layout._replace(errors=layout_errors)
    calls = tmux_env(monkeypatch)
    assert await results(context) == []
    assert not calls


@pytest.mark.asyncio
async def test_unreadable_dotenv_makes_value_matching_unknown(context, monkeypatch):
    context.dotenv_readable = False
    tmux_env(monkeypatch, sessions={"s1": f'ALIAS="{SECRET}"; export ALIAS;\n'})
    [result] = await results(context)
    assert result.state == "unknown"
    assert SECRET not in result.model_dump_json()


@pytest.mark.asyncio
async def test_controller_hit_is_required_fail(context, monkeypatch):
    context.dotenv_readable = False
    monkeypatch.setattr(secrets_env, "_controller_environment", lambda: {"OPERATOR_TOKEN": SECRET})
    tmux_env(monkeypatch)
    [result] = await results(context)
    assert (result.state, result.severity, result.subject) == ("fail", "required", "controller")
    assert result.evidence["variables"] == "OPERATOR_TOKEN"
    assert SECRET not in result.model_dump_json()


@pytest.mark.asyncio
async def test_shell_rendering_decodes_values_without_evaluating_them(context, monkeypatch):
    secret = 'fixture-dollar-${x} with "quotes"\nand \\'
    escaped = "".join("\\" + part if part in '\\$"`' else part for part in secret)
    monkeypatch.setattr(settings, "operator_token", secret)
    tmux_env(monkeypatch, global_vars=f'ALIAS="{escaped}"; export ALIAS;\nunset GH_TOKEN;\n')
    [result] = await results(context)
    assert (result.state, result.subject, result.evidence["variables"]) == ("fail", "tmux:global", "ALIAS")
    assert secret not in result.model_dump_json()


@pytest.mark.asyncio
async def test_credentials_cannot_be_echoed_via_session_or_variable_name(context, monkeypatch, caplog):
    secret = "FAKE_SECRET_IDENTIFIER"
    monkeypatch.setattr(settings, "operator_token", secret)
    tmux_env(monkeypatch, sessions={secret: f'{secret}="{secret}"; export {secret};\n'})
    [result] = await results(context)
    assert result.state == "fail"
    assert secret not in result.model_dump_json()
    assert secret not in caplog.text


@pytest.mark.asyncio
async def test_unavailable_layout_prevents_tmux_probes(context, monkeypatch):
    context.layout = context.layout._replace(errors=["install_root: missing"])
    calls = tmux_env(monkeypatch)
    [result] = await results(context)
    assert result.state == "unknown"
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    ["tmux", "new-session"], ["tmux", "-L", SECRET],
], ids=["subcommand", "secret-value"])
async def test_fix_never_prints_an_unsafe_tmux_prefix(context, monkeypatch, caplog, command):
    context.layout.layout.tmux_command = command
    tmux_env(monkeypatch, global_vars=f'GITHUB_TOKEN="{SECRET}"; export GITHUB_TOKEN;\n')
    [result] = await results(context)
    assert result.state == "fail"
    assert result.fix.kind == "info"
    assert "new-session" not in result.model_dump_json()
    assert SECRET not in result.model_dump_json()
    assert SECRET not in caplog.text
