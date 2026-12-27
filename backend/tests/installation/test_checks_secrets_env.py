import asyncio
from datetime import UTC, datetime

import pytest

from app.config import settings
from app.services.installation import checks
from app.services.installation.checks import secrets_env
from app.services.installation.engine import CheckContext, run_checks
from app.services.installation.layout import InstallationLayout, LayoutResult


SECRET = "synthetic-token-long-enough"


@pytest.fixture
def context(tmp_path, monkeypatch):
    layout = InstallationLayout(
        mode="dedicated", controller_user="controller", agent_user="agent", shared_group="operators",
        install_root=tmp_path, state_dir=tmp_path, work_root=tmp_path,
        controller_unit=None, tmux_unit=None, tmux_command=["tmux"], wsl=False,
    )
    monkeypatch.setattr(settings, "test_instance", False)
    monkeypatch.setattr(settings, "operator_token", SECRET)
    monkeypatch.setattr(settings, "github_token", "")
    monkeypatch.setattr(settings, "github_oauth_client_secret", "")
    monkeypatch.setattr(settings, "_exported_slack_names", ())
    monkeypatch.setattr(secrets_env, "_controller_environment", lambda: {})
    monkeypatch.setattr(checks.shutil, "which", lambda binary: str(tmp_path / "bin/tmux"))
    return CheckContext(LayoutResult(layout, "file", None, []), settings, datetime.now(UTC), None, True)


def tmux_env(monkeypatch, *, global_vars="", sessions=None, hidden_global="", hidden_sessions=None,
             socket="/fixture/tmux.sock"):
    sessions = {"s1": "", "s2": ""} if sessions is None else sessions
    hidden_sessions = {} if hidden_sessions is None else hidden_sessions
    calls = []

    async def read(*argv):
        calls.append(argv)
        command = argv[3:] if argv[1] in {"-S", "-L"} else argv[1:]
        if command == ("display-message", "-p", "#{socket_path}"):
            return f"{socket}\n" if socket else None
        if command == ("show-environment", "-gs"):
            return global_vars
        if command == ("show-environment", "-ghs"):
            return hidden_global
        if command == ("list-sessions", "-F", "#{session_id}\t#{session_name}"):
            return "".join(f"${index}\t{name}\n" for index, name in enumerate(sessions, 1))
        if command[:3] in {("show-environment", "-s", "-t"), ("show-environment", "-hs", "-t")}:
            name = list(sessions)[int(command[3][1:]) - 1]
            output = hidden_sessions.get(name, "") if command[1] == "-hs" else sessions[name]
            if output is Ellipsis:
                await asyncio.Event().wait()
            return output
        pytest.fail(f"Unexpected synthetic read: {command[:2]}")

    monkeypatch.setattr(checks, "read_command", read)
    monkeypatch.setattr(secrets_env, "read_command", read, raising=False)
    return calls


async def results(context):
    return await run_checks(context, ids={"secrets.env_credentials"})


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", ["global", "session", "hidden-global", "hidden-session", "socket", "timeout"])
async def test_env_check_unknown_without_tmux(context, monkeypatch, unavailable):
    monkeypatch.setattr(secrets_env, "TMUX_SESSION_TIMEOUT_SECONDS", 0.02)
    session = {"session": None, "timeout": Ellipsis}.get(unavailable, "")
    tmux_env(
        monkeypatch,
        global_vars=None if unavailable == "global" else "",
        sessions={"s1": "", "s2": session},
        hidden_global=None if unavailable == "hidden-global" else "",
        hidden_sessions={"s2": None} if unavailable == "hidden-session" else {},
        socket=None if unavailable == "socket" else "/fixture/tmux.sock",
    )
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
    assert "-S /fixture/tmux.sock set-environment -u -t '$2' FOO" in result.fix.text
    assert "rotate" in result.fix.text.lower()
    assert SECRET not in result.model_dump_json()
    assert SECRET not in caplog.text
    assert any(call[-4:] == ("show-environment", "-s", "-t", "$1") for call in calls)
    assert any(call[-2:] == ("show-environment", "-gs") for call in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(("variable", "value"), [
    ("GITHUB_OAUTH_CLIENT_SECRET", "fake-unconfigured-value"),
    ("UNRELATED", "fake-configured-oauth-secret"),
])
async def test_oauth_secret_in_tmux_session_fails(context, monkeypatch, caplog, variable, value):
    monkeypatch.setattr(settings, "github_oauth_client_secret", "fake-configured-oauth-secret")
    tmux_env(monkeypatch, sessions={"s1": "", "s2": f'{variable}="{value}"; export {variable};\n'})

    [result] = await results(context)

    assert (result.state, result.severity, result.subject) == ("fail", "required", "tmux:s2")
    assert result.evidence == {"variables": variable}
    assert value not in result.model_dump_json() + caplog.text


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
@pytest.mark.parametrize("case", ["configured", "known-name", "subject", "rendered-fix"])
async def test_credentials_cannot_be_echoed_via_session_or_variable_name(context, monkeypatch, caplog, case):
    secret = {"subject": "global", "rendered-fix": "set-environment"}.get(case, "FAKE_SECRET_IDENTIFIER")
    if case == "configured":
        monkeypatch.setattr(settings, "operator_token", secret)
    variable = secret if case == "configured" else "GH_TOKEN"
    entry = f'{variable}="{secret}"; export {variable};\n'
    if case == "subject":
        tmux_env(monkeypatch, global_vars=entry)
    elif case == "rendered-fix":
        tmux_env(monkeypatch, sessions={"synthetic-session": entry})
    else:
        tmux_env(monkeypatch, sessions={secret: entry}, socket=f"/fixture/{secret}.sock")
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
@pytest.mark.parametrize(("command", "state"), [
    (["tmux", "new-session"], "unknown"), (["tmux", "-L", SECRET], "fail"),
], ids=["subcommand", "secret-value"])
async def test_fix_never_prints_an_unsafe_tmux_prefix(context, monkeypatch, caplog, command, state):
    context.layout.layout.tmux_command = command
    tmux_env(monkeypatch, global_vars=f'GITHUB_TOKEN="{SECRET}"; export GITHUB_TOKEN;\n')
    [result] = await results(context)
    assert result.state == state
    assert (result.fix.kind if result.fix else None) == ("info" if state == "fail" else None)
    assert "new-session" not in result.model_dump_json()
    assert SECRET not in result.model_dump_json()
    assert SECRET not in caplog.text


@pytest.mark.asyncio
async def test_tmux_reads_and_printed_fix_share_the_resolved_socket(context, monkeypatch):
    context.layout.layout.tmux_command = ["tmux", "-L", "named-fixture"]
    calls = tmux_env(monkeypatch, global_vars='GITHUB_TOKEN="synthetic"; export GITHUB_TOKEN;\n')
    [result] = await results(context)
    assert result.state == "fail"
    assert calls[0][1:] == ("-L", "named-fixture", "display-message", "-p", "#{socket_path}")
    assert all(call[1:3] == ("-S", "/fixture/tmux.sock") for call in calls[1:])
    assert "-S /fixture/tmux.sock set-environment -u -g GITHUB_TOKEN" in result.fix.text


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["global", "session"])
async def test_hidden_tmux_entries_are_checked(context, monkeypatch, scope):
    entry = 'GITHUB_TOKEN="synthetic"; export GITHUB_TOKEN;\n'
    tmux_env(monkeypatch, hidden_global=entry if scope == "global" else "",
             hidden_sessions={"s2": entry} if scope == "session" else {})
    [result] = await results(context)
    assert result.state == "fail"
    assert result.subject == ("tmux:global" if scope == "global" else "tmux:s2")


@pytest.mark.asyncio
async def test_exported_token_is_reported(context, monkeypatch):
    # The name is gone from the environment by now. Another credential there stays in the same row.
    monkeypatch.setattr(settings, "_exported_slack_names", ("SLACK_BOT_TOKEN",))
    for environment, variables in (({}, "SLACK_BOT_TOKEN"), ({"GH_TOKEN": SECRET}, "GH_TOKEN, SLACK_BOT_TOKEN")):
        monkeypatch.setattr(secrets_env, "_controller_environment", lambda: environment)
        tmux_env(monkeypatch)
        [result] = await results(context)
        assert (result.state, result.severity, result.subject) == ("fail", "required", "controller")
        assert result.evidence == {"variables": variables, "slack": "off"}
        assert "backend/.env" in result.fix.text and "restart" in result.fix.text


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["SLACK_APP_TOKEN", "SLACK_BOT_TOKEN"])
async def test_slack_tokens_are_looked_for_in_tmux(context, monkeypatch, name):
    monkeypatch.setattr(settings, name.lower(), SECRET[::-1])
    monkeypatch.setattr(settings, "slack_app_token", settings.slack_app_token or "xapp-invented")
    monkeypatch.setattr(settings, "slack_bot_token", settings.slack_bot_token or "xoxb-invented")
    tmux_env(monkeypatch, sessions={"s1": f'{name}="another-invented-value"; export {name};\n', "s2": f'ALIAS="{SECRET[::-1]}"; export ALIAS;\n'})
    rows = await results(context)
    assert [(row.state, row.subject, row.evidence["variables"]) for row in rows] == [
        ("fail", "tmux:s1", name), ("fail", "tmux:s2", "ALIAS")]
    assert SECRET[::-1] not in "".join(row.model_dump_json() for row in rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("present, missing", [("slack_app_token", "SLACK_BOT_TOKEN"), ("slack_bot_token", "SLACK_APP_TOKEN")])
async def test_one_slack_token_only_is_a_warning(context, monkeypatch, present, missing):
    monkeypatch.setattr(settings, present, "invented-slack-token-value")
    tmux_env(monkeypatch)
    exposures, slack = await results(context)
    assert exposures.state == "pass"
    assert (slack.state, slack.subject, slack.evidence) == ("warn", "slack", {"missing": missing})
    assert "invented-slack" not in slack.model_dump_json()
