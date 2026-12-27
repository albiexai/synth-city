"""With required sign-in off, the factory answers as v4.6.1 did (v4.7 SI-A0, #2628).

tests/fixtures/v461_answers.json holds v4.6.1's own answers. Record them only on a copy of that tag:

    git archive v4.6.1 backend | tar -x -C <a new folder>     # then copy this file into its tests/users/
    RECORD_V461_ANSWERS=1 python -B -m pytest tests/users/test_switch_off_is_v461.py

The recorder refuses any other tree. An item that may change an answer edits the line by hand: a failure prints it.
"""

import json
import os
import pwd
import re
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import database
from app.api.v1.agent_bridge import router as agent_bridge
from app.api.v1.cc_bridge import router as cc_bridge
from app.config import Settings, settings
from app.main import app
from app.models.base import configure_sqlite_connection
from app.models.database import AgentTeamPreset, AgentTeamSlot, FactoryUser, MailAgentSession, MailTeamMember, TeamDirector
from app.services.agent_bridge import discovery, terminal_access
from app.services.agent_mail_service import agent_mail_service
from app.services.bridge_terminal_tokens import TerminalTokenStore
from app.services.github_client import GithubUserProfile, github_client
from app.services.installation.checks import permissions, registered_checks, secrets_env
from app.services.installation.engine import CheckContext
from app.services.installation.layout import InstallationLayout, LayoutResult
from app.services.instance_identity import install_factory_instance
from app.services.operations_health_service import operations_health_service
from app.services.user_sessions import create_session
from app.utils import peer_process

# Sign-in is always required since SI-D1, so no factory gives these answers. The cleanup deletes this file.
pytestmark = [pytest.mark.invariant, pytest.mark.skip(reason="the mode without sign-in is gone (SI-D1)")]

ANSWERS = Path(__file__).resolve().parents[1] / "fixtures" / "v461_answers.json"
KEY = "synthetic-v461-operator-key"
AGENT_TOKENS = {"slotless": "synthetic-v461-slotless-agent", "slot-bound": "synthetic-v461-slot-bound-agent"}
_CLIENT, _URL = {"github_oauth_client_id": "synthetic-client"}, {"synth_city_public_url": "https://factory.invalid"}
_ALL = _CLIENT | _URL | {"github_oauth_client_secret": "synthetic-oauth-secret"}
CONFIGURATIONS = {  # GitHub settings, operator key, Mail tokens required
    1: ({}, "", True),
    2: ({}, KEY, True),
    3: ({}, KEY, False),
    4: (_CLIENT | _URL, KEY, True),
    5: (_ALL, KEY, True),
}
SIGNIN_CHECKS = {
    "signin.configured", "signin.allowlist", "users.operator_key_present", "secrets.operator_key_file",
    "permissions.tmux_socket_reachable",
}
NEW_CHECKS = {"signin.local_not_public"}  # v4.7 (SI-A15). They give no row.
PAUSE, MEMBER, ACTORS = "/agent-teams/presets/1/dispatch-pause", "/agent-mail/members/1", "/external/agent-mail/actors"
SEND, CLAIM = "/external/agent-mail/messages", "/users/bootstrap/claim"
TICKET = "/agent-bridge/token?target=deck:0.0&purpose="


def _tab(name):
    return {"actor_key": name, "display_name": f"Fixture {name}", "kind": "browser"}


def _mail(text, recipient=2):  # A signed-in browser may write to the slot-bound member of its team.
    return {"recipient_member_id": recipient, "subject": "Fixture", "body_markdown": text}


def _user(login, **extra):
    return {"github_login": login, "display_name": login, "role": "member", **extra}


# (caller, method, path, body, name for the Mail token in the answer). Later requests see the rows of earlier ones.
# "Bearer x" sends the Mail token saved as x, or one that nobody issued when that request was refused.
REQUESTS = [
    ("nobody", "GET", "health", None),  # /health, outside /api/v1
    ("nobody", "GET", "/health", None),
    ("nobody", "GET", "/auth/status", None),
    ("nobody", "GET", "/agent-teams/presets", None),
    *((who, "PATCH", MEMBER, {"role": f"set by {who}"}) for who in ("nobody", "key", "admin", "member")),
    *((who, "PUT", PAUSE, {"paused": who != "admin", "reason": f"set by {who}"}) for who in ("nobody", "key", "admin", "member")),
    *((who, "GET", "/agent-mail/agent/inbox", None) for who in ("nobody", "slotless", "slot-bound")),
    *((who, "POST", "/agent-mail/messages", _mail(f"from {who}")) for who in ("nobody", "slotless", "slot-bound")),
    ("member", "POST", ACTORS, _tab("tab"), "tab"),
    ("Bearer tab", "POST", SEND, _mail("tab")),
    ("key", "POST", ACTORS, _tab("tool"), "tool"),
    ("Bearer tool", "POST", SEND, _mail("tool")),
    ("nobody", "POST", f"{ACTORS}/1/rotate", None),
    ("key", "POST", f"{ACTORS}/1/rotate", None, "rotated"),
    ("Bearer rotated", "POST", SEND, _mail("rotated")),
    ("member", "POST", "/auth/sign-out", None),
    ("Bearer rotated", "POST", SEND, _mail("rotated, after sign-out")),
    ("Bearer tool", "POST", SEND, _mail("tool, after sign-out")),
    ("key", "POST", CLAIM, {"github_login": "octo-first"}),
    ("key", "DELETE", CLAIM, None),
    ("key", "POST", CLAIM, {"github_login": "octo-first", "github_user_id": 71}),
    ("admin", "POST", "/users", _user("octo-second")),
    ("admin", "POST", "/users", _user("octo-third", github_user_id=73)),
    ("key", "POST", "/users", _user("octo-fourth")),
    ("key", "POST", "/users", _user("octo-fifth", github_user_id=75)),
    *((who, "GET", TICKET + use, None) for use in ("readonly", "interactive") for who in ("nobody", "key", "admin")),
    ("nobody", "GET", "/cc-bridge/token?target=deck:0.0", None),
    # #1292: v4.6.1 accepted these writes. The answers were edited by hand: a write with an unusable Mail token is refused.
    # Without a key (1), a settings write needs no credential. The Mail token refuses it there too.
    ("key + unusable Mail token", "PUT", PAUSE, {"paused": False, "reason": "with an unusable Mail token"}),
    ("unusable Mail token", "POST", "/projects", {"name": "Fixture project", "path": "/fixture"}),
]


def _rows(path):
    with closing(sqlite3.connect(path)) as connection:
        tables = [name for name, in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        found = {}
        for table in tables:
            cursor = connection.execute(f'SELECT rowid, * FROM "{table}" ORDER BY rowid')
            names = [column[0] for column in cursor.description][1:]
            found[table] = {str(row[0]): dict(zip(names, row[1:])) for row in cursor}
        return found


def _row_changes(before, after):
    changes = {}
    for table, rows in after.items():
        old, change = before[table], {}
        for key in old.keys() - rows.keys():
            change[f"-{key}"] = {}
        for key, row in rows.items():
            if key not in old:
                change[f"+{key}"] = {name: value for name, value in row.items() if value is not None}
            elif changed := {name: [old[key][name], row[name]] for name in row if old[key][name] != row[name]}:
                change[key] = changed
        if change:
            changes[table] = dict(sorted(change.items()))
    return changes


def _normal(answer, folder):
    """Replace only what differs between two runs. A token of another form than v4.6.1's stays visible."""
    text = json.dumps(answer, default=str, sort_keys=True)
    text = text.replace(str(folder), "<folder>").replace(f'"{settings.app_version}"', '"<version>"')
    text = re.sub(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(\.\d+)?", "<time>", text)
    text = re.sub(r"(?<=:)20\d{18}(?=\")", "<time>", text)  # the creation time in a factory context key
    text = re.sub(r'(?<=")[\w-]{43}(?=")', "<token>", text, flags=re.ASCII)
    text = re.sub(r"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])", "<digest>", text)
    text = re.sub(r'(?<=")[0-9a-f]{8}-?([0-9a-f]{4}-?){3}[0-9a-f]{12}(?=")', "<uuid>", text)
    return json.loads(text)


async def _seed(sessions):
    async with sessions.begin() as db:
        users = [FactoryUser(github_login=f"fixture-{role}", display_name=f"Fixture {role}", role=role)
                 for role in ("admin", "member")]
        team = AgentTeamPreset(name="Fixture team")
        db.add_all([*users, team])
        await db.flush()
        slot = AgentTeamSlot(preset_id=team.id, display_name="Fixture slot", provider="claude-code",
                             repo_id="fixture", repo_path="/fixture", repo_name="fixture")
        db.add_all([slot, *(TeamDirector(preset_id=team.id, user_id=user.id) for user in users)])
        await db.flush()
        for name, token in AGENT_TOKENS.items():
            place = {"team_preset_id": team.id, "team_slot_id": slot.id} if name == "slot-bound" else {}
            member = MailTeamMember(identity_key=name, display_name=f"Fixture {name}", repo_id="fixture",
                                    repo_path="/fixture", repo_name="fixture", **place)
            db.add(member)
            await db.flush()
            db.add(MailAgentSession(
                member_id=member.id, source="mcp", session_key=name, **place,
                capability_token_hash=agent_mail_service.hash_capability_token(token),
                **({"bound_pane_pid": 4242, "bound_pane_proc_start": "1"} if place else {}),
            ))
        return {user.role: await create_session(db, user.id, "browser", None) for user in users}


def _headers(caller, session_tokens, mail_tokens):
    if caller == "key":
        return {"X-Synth-City-Operator-Token": KEY}
    if caller.endswith("unusable Mail token"):
        key = {"X-Synth-City-Operator-Token": KEY} if caller.startswith("key") else {}
        return key | {"X-Synth-City-Session-Token": "synthetic-never-issued"}
    if caller in session_tokens:
        return {"X-Synth-City-User-Session": session_tokens[caller]}
    if caller in AGENT_TOKENS:
        return {"X-Synth-City-Session-Token": AGENT_TOKENS[caller]}
    if caller.startswith("Bearer "):
        return {"Authorization": f"Bearer {mail_tokens.get(caller.removeprefix('Bearer '), 'synthetic-never-issued')}"}
    return {}


def _isolate(monkeypatch, sessions, folder, configuration):
    github, key, mail_tokens_required = CONFIGURATIONS[configuration]
    values = {**github, "operator_token": key, "mail_capability_tokens_required": mail_tokens_required}
    if "signin_required" in Settings.model_fields:
        values["signin_required"] = False  # C0 turns it on for every other test.
    for name, value in values.items():
        monkeypatch.setattr(settings, name, value)

    async def look_up(*, login=None, access_token=None):
        number = 70 + ["first", "second", "third", "fourth", "fifth"].index(login.removeprefix("octo-")) + 1
        return GithubUserProfile(number, login, f"Name of {login}", "https://avatars.invalid/fixture", None)

    async def tmux(_ctx, *argv):
        return "absent" if "--probe-socket-state" in argv else "$1"

    dotenv = folder / "dotenv"
    dotenv.write_text(f"OPERATOR_TOKEN={key}\n", encoding="utf-8")
    dotenv.chmod(0o600)
    pane = {"tmux_target": "deck:0.0", "pane_id": "%3", "pid": "4242"}
    for target, name, value in (
        (database, "AsyncSessionLocal", sessions), (operations_health_service, "_session", sessions),
        (github_client, "get_user_profile", look_up), (peer_process, "pane_is_alive", lambda *_: True),
        (discovery, "discover_agent_sessions", lambda *_: [pane]),
        (terminal_access, "_resolve_legacy_session", lambda _target: "deck"),
        (agent_bridge, "_terminal_tokens", TerminalTokenStore()), (cc_bridge, "_terminal_tokens", TerminalTokenStore()),
        (permissions, "read_tmux", tmux), (permissions, "read_supervisor_tmux", tmux), (secrets_env, "DOTENV", dotenv),
    ):
        monkeypatch.setattr(target, name, value)


async def _signin_checks(sessions, folder, mode):
    layout = InstallationLayout(
        mode=mode, controller_user=pwd.getpwuid(os.getuid()).pw_name, agent_user="fixture-agent", shared_group=None,
        install_root=folder, state_dir=folder, work_root=folder, controller_unit=None, tmux_unit=None, wsl=False,
    )
    context = CheckContext(LayoutResult(layout, "file", None, []), settings, datetime.now(UTC), sessions, True)
    selected = [check for check in registered_checks() if check.id in SIGNIN_CHECKS | NEW_CHECKS]
    results = [result for check in selected for result in await check.run(context)]
    assert {result.id for result in results} == SIGNIN_CHECKS
    body = [result.model_dump(mode="json", exclude={"area", "checked_at"}) for result in results]
    for result in body:
        if "owner_uid" in result["evidence"]:
            result["evidence"]["owner_uid"] = "<uid>"
    return body


def _unexpected_external_effect(*_args, **_kwargs):
    pytest.fail("A v4.6.1 answer attempted a subprocess or an outbound HTTP request")


@contextmanager
def _forbid_external_effects():
    # ASGITransport is in-process. Block actual sockets through HTTPX and any
    # application subprocess, including helpers that would call git or tmux.
    with (
        patch.object(subprocess, "Popen", _unexpected_external_effect),
        patch.object(httpx.HTTPTransport, "handle_request", _unexpected_external_effect),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _unexpected_external_effect),
    ):
        yield


async def _ask_everything(monkeypatch, folder, configuration, transport=None):
    """Send every request to the real app on a new database, in this process or over ``transport``.

    Return {request: answer} and v4.6.1's column names.
    """
    path = folder / "factory.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    event.listen(engine.sync_engine, "connect", lambda connection, _: configure_sqlite_connection(connection))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    answers, mail_tokens = {}, {}
    try:
        async with engine.begin() as connection:
            await connection.run_sync(database.Base.metadata.create_all)
            await install_factory_instance(connection)
        session_tokens = await _seed(sessions)
        _isolate(monkeypatch, sessions, folder, configuration)
        transport = transport or httpx.ASGITransport(app=app)
        with _forbid_external_effects():
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                before = _rows(path)
                for caller, method, url, body, *save in REQUESTS:
                    name = f"{caller}: {method} {url}"
                    name += " again" if name in answers else ""
                    assert name not in answers
                    response = await client.request(
                        method, "/health" if url == "health" else settings.api_v1_prefix + url, json=body,
                        headers=_headers(caller, session_tokens, mail_tokens),
                    )
                    content = response.json() if response.content else None
                    if save and response.is_success:
                        mail_tokens[save[0]] = content["token"]
                    after = _rows(path)
                    answers[name] = _normal(
                        {"status": response.status_code, "body": content, "rows": _row_changes(before, after)}, folder)
                    before = after
            for mode in ("quick_start", "dedicated"):
                checks = await _signin_checks(sessions, folder, mode)
                answers[f"installation checks: {mode}"] = _normal({"body": checks}, folder)
    finally:
        await engine.dispose()
    issued = [*session_tokens.values(), *mail_tokens.values()]
    assert not [token for token in issued if token in json.dumps(answers)], "An answer holds an issued token"
    return answers


def _without_new_columns(answers, columns):
    """Drop columns that v4.6.1 did not have. A row in a table that v4.6.1 left alone stays a difference."""
    for answer in answers.values():
        changes = answer.get("rows", {})
        for table in changes.keys() & columns.keys():
            kept = {key: {name: row[name] for name in row if name in columns[table]} for key, row in changes[table].items()}
            changes[table] = {key: row for key, row in kept.items() if row or key.startswith("-")}
        if "rows" in answer:
            answer["rows"] = {table: rows for table, rows in changes.items() if rows}
    return answers


def _differences(recorded, actual, configuration):
    return [
        json.dumps({"request": name, "in": [configuration], **actual.get(name, {"status": "not sent"})})
        for name in recorded.keys() | actual.keys() if recorded.get(name) != actual.get(name)
    ]


def _load(configuration):
    lines = json.loads(ANSWERS.read_text(encoding="utf-8"))
    return lines["columns"], {
        line["request"]: {key: value for key, value in line.items() if key not in {"request", "in"}}
        for line in lines["answers"] if configuration in line["in"]
    }


def _record(answers, configuration, folder):
    if settings.app_version != "4.6.1" or "signin_required" in Settings.model_fields:
        pytest.fail("Record only on the tag v4.6.1. This tree is not v4.6.1.", pytrace=False)
    merged = {}
    for number in CONFIGURATIONS:
        known = answers if number == configuration else _load(number)[1] if ANSWERS.exists() else {}
        for name, answer in known.items():
            merged.setdefault(name, {}).setdefault(json.dumps(answer), []).append(number)
    touched = {table for lines in merged.values() for line in lines for table in json.loads(line).get("rows", {})}
    with closing(sqlite3.connect(folder / "factory.db")) as connection:
        columns = {table: [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')] for table in touched}
    written = ",\n".join(f"  {json.dumps(table)}: {json.dumps(columns[table])}" for table in sorted(columns))
    lines = ",\n".join(
        json.dumps({"request": name, "in": numbers, **json.loads(answer)})
        for name, distinct in merged.items() for answer, numbers in distinct.items()
    )
    ANSWERS.write_text(f'{{"columns": {{\n{written}\n}},\n"answers": [\n{lines}\n]}}\n', encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("configuration", CONFIGURATIONS)
async def test_switch_off_answers_as_v461(configuration, monkeypatch, tmp_path):
    answers = await _ask_everything(monkeypatch, tmp_path, configuration)
    if os.environ.get("RECORD_V461_ANSWERS"):
        _record(answers, configuration, tmp_path)
    columns, recorded = _load(configuration)
    if different := _differences(recorded, _without_new_columns(answers, columns), configuration):
        pytest.fail("These answers are not v4.6.1's:\n" + "\n".join(different), pytrace=False)


@pytest.mark.parametrize("part", ["status", "body", "rows"])
def test_one_changed_answer_is_a_difference(part):
    _, recorded = _load(5)
    _, actual = _load(5)
    name = f"key: PATCH {MEMBER}"
    actual[name][part] = "changed"
    assert [json.loads(line)["request"] for line in _differences(recorded, actual, 5)] == [name]


@pytest.mark.parametrize("sign", ["version", "switch"])
def test_recorder_refuses_a_later_tree(sign, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "app_version", "4.7.0" if sign == "version" else "4.6.1")
    if sign == "switch":
        monkeypatch.setitem(Settings.model_fields, "signin_required", Settings.model_fields["debug"])
    monkeypatch.setitem(globals(), "ANSWERS", tmp_path / "answers.json")
    sqlite3.connect(tmp_path / "factory.db").close()
    with pytest.raises(pytest.fail.Exception, match="Record only on the tag v4.6.1"):
        _record({}, 1, tmp_path)
    assert not ANSWERS.exists()
