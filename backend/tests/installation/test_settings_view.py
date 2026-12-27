"""Settings in force: fail-closed classification and secrets shown only as set or not set."""
import builtins
import io
import itertools
import json
import logging
import os

import pytest
from pydantic import AliasChoices, Field, ValidationError
from pydantic_settings import SettingsConfigDict, SettingsError

from app.config import RETIRED_SETTINGS, Settings, load_settings
from app.services.installation import settings_view
from app.services.installation.settings_view import (
    DISPLAYABLE_SETTINGS, SECRET_SETTINGS, UnclassifiedSettingError, classify, settings_in_force,
)

pytestmark = pytest.mark.invariant

OPERATOR_VALUE = "operator-FAKE-value-0001"
GITHUB_VALUE = "github-FAKE-value-0002"
NEW_GITHUB_VALUE = "github-FAKE-newer-0003"


def _rows(settings, env, dotenv_path):
    return {row.name: row for row in settings_in_force(settings, env, dotenv_path)}


def _shown(settings, name):
    """The page shows an unset session limit as the number that applies."""
    built_in = {"user_session_max_hours": 168, "user_session_idle_minutes": 720}
    value = getattr(settings, name)
    return settings_view._render(built_in.get(name) if value is None else value)


def test_unset_session_limits_show_the_built_in_numbers(tmp_path):
    """The same number in .env changes something: it then also limits a remembered session."""
    dotenv = tmp_path / ".env"
    dotenv.write_text("USER_SESSION_MAX_HOURS=168\nUSER_SESSION_IDLE_MINUTES=720\n")
    current = Settings(_env_file=None)
    for path, expected in ((tmp_path / "missing.env", (False, None)), (dotenv, (True, True))):
        rows = _rows(current, {}, path)
        for name, number in (("user_session_max_hours", "168"), ("user_session_idle_minutes", "720")):
            row = rows[name]
            assert (row.value, row.is_set, row.env_line) == (number, True, f"{name.upper()}={number}")
            assert (row.restart_needed, row.pending_value) == (expected[0], number if expected[1] else None)


def test_every_setting_is_classified():
    assert set(Settings.model_fields) == DISPLAYABLE_SETTINGS | SECRET_SETTINGS
    assert not DISPLAYABLE_SETTINGS & SECRET_SETTINGS


def test_no_secret_like_setting_is_displayable():
    hidden = {name for name, field in Settings.model_fields.items() if field.repr is False}
    named = {name for name in Settings.model_fields if any(word in name for word in ("token", "secret", "key", "password"))}
    assert hidden | named <= SECRET_SETTINGS


def test_new_field_must_be_classified():
    class WithNewField(Settings):
        brand_new_setting: str = "x"

    with pytest.raises(UnclassifiedSettingError, match="unclassified: brand_new_setting"):
        classify(WithNewField)
    with pytest.raises(UnclassifiedSettingError):
        settings_in_force(WithNewField(_env_file=None), {}, settings_view.Path("/nonexistent/.env"))


def test_secret_shown_as_set_only(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    dotenv = tmp_path / ".env"
    oauth = {
        "github_oauth_client_id": "fake-oauth-client",
        "github_oauth_client_secret": "fake-oauth-secret",
        "github_oauth_base_url": "https://oauth.example",
    }
    new_oauth = {name: f"{value}-pending" for name, value in oauth.items()}
    dotenv.write_text(f"github_token={NEW_GITHUB_VALUE}\n" + "".join(
        f"{name}={value}\n" for name, value in new_oauth.items()
    ))
    current = Settings(_env_file=None, operator_token=OPERATOR_VALUE, github_token=GITHUB_VALUE, **oauth)
    rows = _rows(current, {}, dotenv)

    assert rows["operator_token"].is_set and rows["operator_token"].value is None
    assert not rows["github_app_private_key_path"].is_set
    assert rows["github_token"].pending_change and rows["github_token"].pending_value is None
    for row in rows.values():
        if row.secret:
            assert row.env_line == f"{row.env_name}="
    for name in oauth:
        assert name in SECRET_SETTINGS
        row = rows[name]
        assert row.is_set and row.pending_change
        assert row.value is None and row.pending_value is None
    dumped = json.dumps([row.model_dump() for row in rows.values()]) + caplog.text
    for value in (OPERATOR_VALUE, GITHUB_VALUE, NEW_GITHUB_VALUE, *oauth.values(), *new_oauth.values()):
        assert value not in dumped


def test_source_and_restart_needed(tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text("port=9001\nhost=127.0.0.1\nharness_agent_user=from-dotenv\nwake_followup_delay_seconds=300\n")
    current = Settings(_env_file=None, harness_agent_user="from-env", host="127.0.0.1")
    rows = _rows(current, {"HARNESS_AGENT_USER": "from-env"}, dotenv)

    assert rows["harness_agent_user"].source == "environment"
    assert not rows["harness_agent_user"].restart_needed  # the environment wins over .env
    assert rows["host"].source == "dotenv" and not rows["host"].restart_needed
    assert rows["port"].source == "dotenv" and rows["port"].restart_needed and rows["port"].pending_value == "9001"
    assert rows["wake_followup_delay_seconds"].pending_value == "300"
    assert rows["debug"].source == "default" and not rows["debug"].restart_needed
    # A value removed from .env falls back to its default at the next start.
    removed = _rows(Settings(_env_file=None, port=9100), {}, tmp_path / "missing.env")
    assert removed["port"].restart_needed and removed["port"].pending_value == "8000"


def test_unreadable_dotenv_makes_no_source_or_restart_claim(tmp_path, monkeypatch):
    dotenv = tmp_path / ".env"
    dotenv.write_text("port=9200\n")
    reads = []

    def unreadable(path):
        reads.append(path)
        raise PermissionError("denied")

    monkeypatch.setattr(settings_view, "dotenv_values", unreadable)
    report = settings_view.settings_report(Settings(_env_file=None, port=9200), {"HOST": "127.0.0.1"}, dotenv)
    rows = {row.name: row for row in report.rows}
    assert report.dotenv == "unreadable" and len(reads) == 1  # one read serves the state and the comparison
    # The controller runs port 9200. An unreadable file does not mean the value was removed.
    assert rows["port"].source == "unknown" and not rows["port"].restart_needed and rows["port"].pending_value is None
    assert rows["host"].source == "environment"
    assert not any(row.restart_needed for row in report.rows)


def test_value_the_controller_would_refuse_is_not_restart_advice(tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"installation_check_interval_seconds=0\nport=not-a-number\nhost=10.9.8.7\ngithub_token={NEW_GITHUB_VALUE}\n")
    report = settings_view.settings_report(Settings(_env_file=None, github_token=GITHUB_VALUE), {}, dotenv)
    # Startup refuses the whole file: no setting changes at the next start, and no refused value is shown.
    assert report.dotenv == "invalid" and report.invalid_fields == ["installation_check_interval_seconds", "port"]
    assert not any(row.restart_needed or row.pending_value or row.pending_change for row in report.rows)
    dumped = report.model_dump_json()
    assert not any(value in dumped for value in ("not-a-number", "10.9.8.7", NEW_GITHUB_VALUE))
    # The environment wins over .env, so a refused .env value that the environment overrides is not a refusal.
    overridden = settings_view.settings_report(
        Settings(_env_file=None, installation_check_interval_seconds=30), {"INSTALLATION_CHECK_INTERVAL_SECONDS": "30"}, dotenv)
    assert overridden.invalid_fields == ["port"]


def test_settings_page_shows_no_value(tmp_path, monkeypatch, real_startup):
    app, bot = "xapp-invented-app-token", "xoxb-invented-bot-token"
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"SLACK_APP_TOKEN={app}\nSLACK_BOT_TOKEN={bot}\n")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-invented-exported-token")
    # While a name is exported, the next start leaves both tokens empty again: the page promises no change.
    for current, is_set, bot_source in ((Settings(_env_file=dotenv, slack_bot_token=bot), True, "dotenv"),
                                        (load_settings(_env_file=dotenv), False, "environment")):
        rows = [row for row in settings_in_force(current, dict(os.environ), dotenv)
                if row.name.startswith("slack_")]
        assert [(row.name, row.secret, row.is_set, row.source) for row in rows] == [
            ("slack_app_token", True, is_set, "dotenv"), ("slack_bot_token", True, is_set, bot_source)]
        for row in rows:
            assert row.value is None and row.env_line == f"{row.env_name}="
            assert not (row.restart_needed or row.pending_change or row.pending_value)
            assert "invented" not in row.model_dump_json()


def test_required_sign_in_forces_mail_tokens_without_a_restart(tmp_path, real_startup):
    dotenv = tmp_path / ".env"
    dotenv.write_text("MAIL_CAPABILITY_TOKENS_REQUIRED=false\n")
    row = _rows(Settings(_env_file=dotenv), {}, dotenv)["mail_capability_tokens_required"]
    assert row.is_set and row.forced_by == "required sign-in"
    assert not row.restart_needed and not row.pending_change


@pytest.mark.parametrize("value", ["true", "", "pasted-by-mistake"])
@pytest.mark.parametrize("name", RETIRED_SETTINGS)
def test_a_retired_setting_has_a_row_only_while_it_is_set(tmp_path, real_startup, name, value):
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"{name.upper()}={value}\nPORT=8123\n")
    unset, in_file = Settings(_env_file=None), Settings(_env_file=dotenv)
    line = {name.upper(): value}
    for current, env, path, source in (
        (in_file, {}, dotenv, "dotenv"), (Settings(_env_file=None, **{name: value}), line, tmp_path / "none", "environment"),
    ):
        report = settings_view.settings_report(current, env, path)
        [row] = [row for row in report.rows if row.name == name]
        assert row.model_dump() == {
            "name": name, "env_name": name.upper(), "env_line": f"{name.upper()}=", "secret": True, "value": None,
            "is_set": True, "source": source, "restart_needed": False, "pending_value": None, "pending_change": False,
            "no_longer_used": True,
        }
        assert "pasted-by-mistake" not in report.model_dump_json()
    # Only a retired setting has the note, and without a value there is no row.
    assert [row["name"] for row in report.model_dump()["rows"] if "no_longer_used" in row] == [name]
    assert name not in _rows(unset, {}, dotenv)


def test_copy_line_ignores_pending_value_and_round_trips_as_dotenv(tmp_path, monkeypatch, real_startup):
    monkeypatch.delenv("APP_NAME", raising=False)
    monkeypatch.setenv("COPY_LINE_TEST_EXPANSION", "synthetic-expansion")
    current_name = '  Work # "quote" and \\ ${COPY_LINE_TEST_EXPANSION}\nnext\t '
    current = Settings(_env_file=None, app_name=current_name, port=8001)
    pending = tmp_path / "pending.env"
    pending.write_text("app_name=pending\nport=9001\n")
    rows = _rows(current, {}, pending)
    assert rows["port"].env_line == "PORT=8001"
    assert rows["port"].pending_value == "9001"
    app_name = rows["app_name"]
    assert app_name.env_name == "APP_NAME"
    assert app_name.env_line.startswith('APP_NAME="  Work #')
    assert "\n" not in app_name.env_line
    copied = tmp_path / "copied.env"
    copied.write_text(app_name.env_line + "\n")
    assert Settings(_env_file=copied).app_name == current_name


def test_copy_key_matches_case_sensitive_alias_and_environment_prefix(tmp_path, real_startup):
    class AliasedSettings(Settings):
        model_config = SettingsConfigDict(env_prefix="App_", case_sensitive=True)
        port: int = Field(default=8000, validation_alias=AliasChoices("LegacyPort", "OlderPort"))

    dotenv = tmp_path / ".env"
    dotenv.write_text("LegacyPort=8123\nApp_app_name=Example\n")
    current = AliasedSettings(_env_file=dotenv)
    assert current.port == 8123 and current.app_name == "Example"
    rows = _rows(current, {}, dotenv)
    assert (rows["port"].env_name, rows["port"].env_line, rows["port"].source) == (
        "LegacyPort", "LegacyPort=8123", "dotenv",
    )
    assert rows["app_name"].env_line == "App_app_name=Example"


@pytest.mark.parametrize("text", [
    "port=9100\nwake_followup_delay_seconds=300\n",
    'cors_origins=["http://a.test"]\nport=9100\n',
    "no_such_setting=1\nport=9100\n",
    "PATH=/opt/other\nport=9100\n",  # an undeclared entry that the environment also holds
    "installation_check_interval_seconds=0\n",
    "cors_origins=not-json\n",
], ids=["valid", "json-list", "undeclared", "undeclared-in-environment", "constraint", "bad-json"])
def test_prediction_matches_the_real_startup(tmp_path, real_startup, text):
    dotenv = tmp_path / ".env"
    dotenv.write_text(text)
    assert "PATH" in os.environ
    current = Settings(_env_file=None)
    try:
        started = Settings(_env_file=dotenv)
    except (ValidationError, SettingsError):  # a list that is not JSON is a settings error, not a validation error
        started = None
    report = settings_view.settings_report(current, dict(os.environ), dotenv)
    # The page advises a restart only when the controller would start with the file.
    assert (report.dotenv == "ok") == (started is not None)
    if started is None:
        assert report.dotenv == "invalid" and not any(row.restart_needed for row in report.rows)
        return
    for row in report.rows:
        if not row.secret:
            assert (row.pending_value if row.restart_needed else row.value) == _shown(started, row.name), row.name


def test_settings_error_reports_the_field_name_only(tmp_path):
    """#2135: a list that is not JSON is a SettingsError; the report names the field and never shows the message."""
    path = tmp_path / ".env"
    path.write_text("cors_origins=not-json\n", encoding="utf-8")

    report = settings_view.settings_report(Settings(_env_file=None), {}, path)

    assert report.dotenv == "invalid" and report.invalid_fields == ["cors_origins"]
    dumped = report.model_dump_json()
    assert "not-json" not in dumped and "error parsing value" not in dumped


def test_valid_file_is_opened_once(tmp_path, monkeypatch, real_startup):
    dotenv = tmp_path / ".env"
    dotenv.write_text("port=9100\n")
    monkeypatch.chdir(tmp_path)  # the model's own default file is .env in the working directory
    opened = []
    real_open = io.open

    def counting(file, *args, **kwargs):
        if isinstance(file, (str, os.PathLike)) and os.path.abspath(file) == str(dotenv):
            opened.append(file)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting)
    monkeypatch.setattr(io, "open", counting)
    report = settings_view.settings_report(Settings(_env_file=None), {}, dotenv)
    assert report.dotenv == "ok" and {row.name: row.pending_value for row in report.rows}["port"] == "9100"
    assert len(opened) == 1


def test_prediction_matches_the_real_startup_for_every_combination(tmp_path, monkeypatch, real_startup):
    """List values (decoded before the environment wins), scalars and constraints, with and without overrides."""
    cors_file = [None, "null", "[]", '["http://a.test"]', "not-json"]
    cors_env = [None, '["http://e.test"]', "not-json"]
    interval_file, interval_env = [None, "0", "60"], [None, "30"]
    port_file = [None, "9100", "x"]
    baseline = Settings(_env_file=None)
    dotenv = tmp_path / ".env"
    mismatches = []
    for cors_f, cors_e, int_f, int_e, port_f in itertools.product(cors_file, cors_env, interval_file, interval_env, port_file):
        combo = {"cors_file": cors_f, "cors_env": cors_e, "interval_file": int_f, "interval_env": int_e, "port_file": port_f}
        lines = [f"{name}={value}" for name, value in
                 (("cors_origins", cors_f), ("installation_check_interval_seconds", int_f), ("port", port_f)) if value is not None]
        dotenv.write_text("\n".join(lines) + "\n")
        with monkeypatch.context() as scoped:
            for name, value in (("CORS_ORIGINS", cors_e), ("INSTALLATION_CHECK_INTERVAL_SECONDS", int_e)):
                if value is not None:
                    scoped.setenv(name, value)
            try:
                current = Settings(_env_file=None)  # what runs now, with this environment
            except (ValidationError, SettingsError):
                current = baseline
            try:
                started = Settings(_env_file=dotenv)
            except (ValidationError, SettingsError):
                started = None
            report = settings_view.settings_report(current, dict(os.environ), dotenv)
        if (report.dotenv == "ok") != (started is not None):
            mismatches.append((combo, "startup would " + ("fail" if started is None else "succeed"), report.dotenv))
        elif started is not None:
            for row in report.rows:
                if not row.secret and row.source != "environment":
                    after = row.pending_value if row.restart_needed else row.value
                    if after != _shown(started, row.name):
                        mismatches.append((combo, row.name))
        else:
            assert not any(row.restart_needed for row in report.rows), combo
    assert mismatches == []
