"""The two Slack tokens come from backend/.env only. Every value is invented."""
import json
import os
import subprocess
import sys

import pytest

from app.config import SLACK_SETTINGS, load_settings, slack_set_up

APP, BOT = "xapp-invented-app-token", "xoxb-invented-bot-token"

pytestmark = pytest.mark.usefixtures("real_startup")


@pytest.fixture
def dotenv(tmp_path):
    path = tmp_path / ".env"
    path.write_text(f"SLACK_APP_TOKEN={APP}\nslack_bot_token={BOT}\n")
    return path


def _child_environment():
    """What a process that the controller starts now can see."""
    code = "import json, os; print(json.dumps(dict(os.environ)))"
    return json.loads(subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout)


def _assert_child_sees_no_token():
    child = _child_environment()
    assert child["SYNTHETIC_MARKER"] == "inherited"  # the child does get this process's environment
    assert not [name for name in child if name.lower() in SLACK_SETTINGS]
    assert not [name for name, value in child.items() if APP in value or BOT in value]


def test_env_file_tokens_are_read(dotenv):
    settings = load_settings(_env_file=dotenv)
    assert (settings.slack_app_token, settings.slack_bot_token) == (APP, BOT)
    assert slack_set_up(settings) and settings.exported_slack_names == ()
    assert APP not in repr(settings) and BOT not in repr(settings)


def test_env_file_tokens_are_not_in_a_child_environment(dotenv, monkeypatch):
    monkeypatch.setenv("SYNTHETIC_MARKER", "inherited")
    assert slack_set_up(load_settings(_env_file=dotenv))
    _assert_child_sees_no_token()


@pytest.mark.parametrize("exported", [
    {"SLACK_APP_TOKEN": APP, "SLACK_BOT_TOKEN": BOT}, {"SLACK_APP_TOKEN": APP}, {"Slack_Bot_Token": BOT},
    {"slack_bot_token": ""},
])
def test_exported_token_turns_slack_off(dotenv, monkeypatch, exported):
    for name, value in exported.items():
        monkeypatch.setenv(name, value)
    settings = load_settings(_env_file=dotenv)
    assert (settings.slack_app_token, settings.slack_bot_token) == ("", "")
    assert not slack_set_up(settings)
    assert settings.exported_slack_names == tuple(sorted(exported))


def test_exported_token_is_not_in_a_child_environment(dotenv, monkeypatch):
    monkeypatch.setenv("SYNTHETIC_MARKER", "inherited")
    monkeypatch.setenv("SLACK_APP_TOKEN", APP)
    monkeypatch.setenv("slack_Bot_token", BOT)
    load_settings(_env_file=dotenv)
    _assert_child_sees_no_token()


def test_the_shared_settings_are_built_this_way(dotenv):
    """The import of `app.config` is the start of the controller: afterwards the tokens are gone."""
    code = ("import json, os; from app.config import settings, slack_set_up; "
            "print(json.dumps([slack_set_up(settings), settings.exported_slack_names, "
            "[name for name in os.environ if 'slack' in name.lower()]]))")
    env = {"PATH": os.environ["PATH"], "HOME": str(dotenv.parent), "PYTHONPATH": os.getcwd()}
    for exported, expected in (({}, [True, [], []]), ({"SLACK_APP_TOKEN": APP}, [False, ["SLACK_APP_TOKEN"], []])):
        done = subprocess.run([sys.executable, "-B", "-c", code], cwd=dotenv.parent, env=env | exported,
                              capture_output=True, text=True)
        assert done.returncode == 0 and json.loads(done.stdout) == expected


@pytest.mark.parametrize("line", [f"SLACK_APP_TOKEN={APP}", f"SLACK_BOT_TOKEN={BOT}", f"SLACK_APP_TOKEN={APP}\nSLACK_BOT_TOKEN=' '"])
def test_one_token_only_is_off(dotenv, line):
    dotenv.write_text(line + "\n")
    assert not slack_set_up(load_settings(_env_file=dotenv))
