"""Everyone must sign in (v4.7 SI-D1). "Can a person sign in with GitHub" is another question (SI-A1)."""

import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app import database
from app.config import RETIRED_SETTINGS, Settings, settings
from app.main import app
from app.models.database import FactoryUser
from app.services.github_client import github_client
from app.services.user_bootstrap import bootstrap_user_id
from app.services.user_sessions import github_signin_available
from tests.users.test_github_signin import START, START_BODY
from tests.users.test_user_sessions import issue_session
from tests.users.test_users_api import refusal
from tests.users.test_users_api import user_store as user_store

pytestmark = pytest.mark.invariant

REPOSITORY = Path(__file__).resolve().parents[3]
API = settings.api_v1_prefix
STATUS = f"{API}/auth/status"
SENTINEL = "synthetic-value-of-an-old-setting"
SETTINGS_WRITE = f"{API}/agent-mail/members/-1"  # answers 404 to a caller who may write
THREE_SETTINGS = {
    "github_oauth_client_id": "synthetic-client",
    "github_oauth_client_secret": "synthetic-oauth-secret",
    "synth_city_public_url": "https://factory.invalid",
}


@pytest.fixture
def configure(monkeypatch):
    def apply(**values):
        for name, value in values.items():
            monkeypatch.setattr(settings, name, value)

    return apply


@pytest_asyncio.fixture
async def client(user_store, monkeypatch):  # noqa: F811
    monkeypatch.setattr(database, "AsyncSessionLocal", user_store)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "value"), [
    *((name, value) for name in THREE_SETTINGS for value in ("", "  ")),
    *(("synth_city_public_url", value) for value in (
        "http://factory.invalid", "https://person@factory.invalid", "https://factory.invalid?a=1",
        "https://factory.invalid#part", "http://127.0.0.1:8000",
    )),
])
async def test_half_finished_github_settings_do_not_offer_github(client, configure, name, value):
    configure(github_device_flow_enabled=True, **THREE_SETTINGS | {name: value})
    assert not github_signin_available()
    assert refusal(await client.post(START, json=START_BODY)) == (404, "signin_not_configured")
    status = (await client.get(STATUS)).json()
    assert (status["signin_enabled"], status["device_flow_enabled"]) == (True, False)


@pytest.mark.asyncio
async def test_three_settings_are_enough(client, configure):
    configure(**THREE_SETTINGS, operator_token="")
    assert github_signin_available()
    assert (await client.post(START, json=START_BODY)).status_code == 200
    # A test instance has a loopback address instead of a public one.
    configure(synth_city_public_url="http://127.0.0.1:8123", test_instance=True)
    assert github_signin_available()


@pytest.mark.asyncio
async def test_status_reports_both_questions(client, configure):
    on = (await client.get(STATUS)).json()
    assert on == {"instance_id": on["instance_id"], "signin_enabled": True, "device_flow_enabled": False,
                  "github_signin_available": False, "remembered_sessions": True,
                  "local_signin_available": False}  # the client's Host is not local
    configure(**THREE_SETTINGS, github_device_flow_enabled=True)
    assert (await client.get(STATUS)).json() == on | {"device_flow_enabled": True, "github_signin_available": True}


@pytest.mark.asyncio
async def test_bootstrap_id_without_an_operator_key(user_store):  # noqa: F811
    async with user_store.begin() as db:
        user_id = await bootstrap_user_id(db)
        assert await db.scalar(select(FactoryUser.id).where(FactoryUser.is_bootstrap.is_(True))) == user_id


def load_settings(folder, dotenv, environment, script):
    # The suite replaces settings loading, so a new process reads a real .env and a real environment.
    (folder / ".env").write_text(dotenv, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-B", "-c", script], cwd=folder, capture_output=True, text=True, timeout=30,
        env={"HOME": str(folder), "PYTHONPATH": str(REPOSITORY / "backend"), **environment},
    )


@pytest.mark.parametrize(("dotenv", "environment"), [
    ("", {}), ("MAIL_CAPABILITY_TOKENS_REQUIRED=false\n", {}), ("", {"MAIL_CAPABILITY_TOKENS_REQUIRED": "false"}),
])
def test_nothing_turns_the_mail_tokens_off(tmp_path, dotenv, environment):
    run = load_settings(tmp_path, dotenv, environment,
                        "from app.config import settings; print(settings.mail_capability_tokens_required)")
    assert (run.returncode, run.stdout) == (0, "True\n"), run.stderr


def test_the_retired_settings():
    """Do not take a name out before v4.8: the controller would not start with an old line in .env."""
    assert RETIRED_SETTINGS == ("signin_required",)
    for name in RETIRED_SETTINGS:
        field = Settings.model_fields[name]
        assert (field.annotation, field.default) == (str | None, None)


@pytest.mark.parametrize("name", RETIRED_SETTINGS)
def test_the_controller_starts_with_any_value_of_a_retired_setting(tmp_path, name):
    script = f"import json; from app.config import settings; print(json.dumps(settings.{name}))"
    for value in ("true", "false", "", SENTINEL):
        for dotenv, environment in ((f"{name.upper()}={value}\n", {}), ("", {name.upper(): value})):
            run = load_settings(tmp_path, dotenv, environment, script)
            assert (run.returncode, run.stdout == json.dumps(value) + "\n", run.stderr == "") == (0, True, True)


@pytest.mark.asyncio
async def test_the_settings_page_hides_the_value_of_a_retired_setting(client, user_store, configure, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    configure(**dict.fromkeys(RETIRED_SETTINGS, SENTINEL))
    _, _, admin = await issue_session(user_store, "fixture-admin", role="admin")
    response = await client.get(f"{API}/installation/settings", headers=admin)
    assert response.status_code == 200
    rows = {row["name"]: row for row in response.json()["rows"]}
    for name in RETIRED_SETTINGS:
        assert (rows[name]["value"], rows[name]["is_set"], rows[name]["no_longer_used"]) == (None, True, True)
    # Plain booleans: a failure must not print the text that holds the value.
    shown = [SENTINEL in text for text in (response.text, caplog.text, repr(settings))]
    assert shown == [False, False, False]


def test_an_unknown_setting_still_stops_the_controller(tmp_path):
    run = load_settings(tmp_path, "SIGNIN_REQUIRD=true\n", {}, "import app.config")
    assert run.returncode != 0 and "extra_forbidden" in run.stderr


@pytest.mark.asyncio
async def test_setup_without_a_key(client, user_store, monkeypatch, tmp_path):  # noqa: F811
    async def repository(*_args, **_kwargs):
        return {"default_branch": "main"}

    async def labels(*_args, **_kwargs):
        return ["dispatch", "design"]

    monkeypatch.setattr(github_client, "get_repository", repository)
    monkeypatch.setattr(github_client, "list_repo_labels", labels)
    _, _, admin = await issue_session(user_store, "fixture-admin", role="admin")
    request = {
        "repo_owner": "example", "repo_name": "synthetic-repo", "repo_path": str(tmp_path / "absent"),
        "dispatch_label": "dispatch", "design_label": "design", "dispatch_auth_mode": "token",
    }
    preflight = f"{API}/factory/setup-preflight"
    response = await client.post(preflight, json=request, headers=admin)
    assert response.status_code == 200, response.text
    assert response.json()["checks"]["operator_credential"] == {
        "status": "ready", "code": "operator_token_not_required", "remedy": "No action is required for this check.",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("old_switch", [None, "false", SENTINEL])
async def test_no_key_write_needs_a_person(client, user_store, configure, old_switch):  # noqa: F811
    configure(signin_required=old_switch)
    _, _, member = await issue_session(user_store, "fixture-member")
    _, _, admin = await issue_session(user_store, "fixture-admin", role="admin")
    assert refusal(await client.patch(SETTINGS_WRITE, json={})) == (401, "signin_required")
    assert refusal(await client.patch(SETTINGS_WRITE, json={}, headers=member)) == (403, "admin_required")
    assert refusal(await client.patch(SETTINGS_WRITE, json={}, headers=admin)) == (404, "Member not found")


@pytest.mark.asyncio
async def test_no_key_raw_file_needs_an_admin(client, user_store):  # noqa: F811
    _, _, member = await issue_session(user_store, "fixture-member")
    _, _, admin = await issue_session(user_store, "fixture-admin", role="admin")
    for headers, expected in (({}, 401), (member, 403), (admin, 200)):
        response = await client.get(f"{API}/config/raw", headers=headers,
                                    params={"path": str(Path.home() / ".claude" / "settings.json")})
        assert response.status_code == expected, response.text


def test_dev_script_starts_with_sign_in_on(tmp_path):
    # A copy of the script with stub commands: it looks for no real process, sends no signal and opens no port.
    for folder in ("scripts", "backend/venv/bin", "frontend/node_modules", "stubs"):
        (tmp_path / folder).mkdir(parents=True)
    script = Path(shutil.copy(REPOSITORY / "scripts" / "dev.sh", tmp_path / "scripts"))
    (tmp_path / "backend/venv/bin/activate").touch()
    started = tmp_path / "web-app-started"
    stubs = dict.fromkeys(("ps", "pgrep", "lsof"), "exit 1") | {
        "uvicorn": "exit 0",
        "npm": f"touch '{started}'",
        # With sign-in on, only /health answers without a credential.
        "curl": 'for url; do :; done; [ "$url" = "http://127.0.0.1:8000/health" ] || exit 22',
    }
    for name, body in stubs.items():
        (tmp_path / "stubs" / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (tmp_path / "stubs" / name).chmod(0o755)
    run = subprocess.run(
        ["bash", str(script)], cwd=tmp_path, capture_output=True, text=True, timeout=60,
        env={"HOME": str(tmp_path), "PATH": os.pathsep.join([str(tmp_path / "stubs"), "/usr/bin", "/bin"])},
    )
    assert run.returncode == 0 and started.exists(), run.stdout + run.stderr
