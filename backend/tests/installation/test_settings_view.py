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
    dotenv.write_text(f"github_token={NEW_GITHUB_VALUE}\nport=not-a-number\n")
    current = Settings(_env_file=None, operator_token=OPERATOR_VALUE, github_token=GITHUB_VALUE)
    rows = _rows(current, {}, dotenv)

    assert rows["operator_token"].is_set and rows["operator_token"].value is None
    assert not rows["github_app_private_key_path"].is_set
    assert rows["github_token"].pending_change and rows["github_token"].pending_value is None
    dumped = json.dumps([row.model_dump() for row in rows.values()]) + caplog.text
    for value in (OPERATOR_VALUE, GITHUB_VALUE, NEW_GITHUB_VALUE, "not-a-number"):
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
