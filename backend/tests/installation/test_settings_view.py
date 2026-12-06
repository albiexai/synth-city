"""Settings in force: fail-closed classification and secrets shown only as set or not set."""
import json
import logging

import pytest

from app.config import Settings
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
    dotenv.write_text(f"github_token={NEW_GITHUB_VALUE}\n")
    current = Settings(_env_file=None, operator_token=OPERATOR_VALUE, github_token=GITHUB_VALUE)
    rows = _rows(current, {}, dotenv)

    assert rows["operator_token"].is_set and rows["operator_token"].value is None
    assert not rows["github_app_private_key_path"].is_set
    assert rows["github_token"].pending_change and rows["github_token"].pending_value is None
    dumped = json.dumps([row.model_dump() for row in rows.values()]) + caplog.text
    for value in (OPERATOR_VALUE, GITHUB_VALUE, NEW_GITHUB_VALUE):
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
