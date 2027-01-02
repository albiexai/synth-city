"""The charter and the chat revision of a Supervisor that the factory started (CV-D1, #2758)."""
from datetime import datetime
import json
from pathlib import Path
import re
import shlex
import sys
import tomllib
from unittest.mock import Mock

import pytest

from app.config import ALLOWABLE_PERMISSION_MODES, settings
from app.models.database import AgentTeamSlot, ConversationConfirmation, ConversationMessage, SupervisorSession
from app.services import agent_mail_install_service as mail_install
from app.services.agent_team_service import agent_team_service
from app.services.conversation import header, worker
from app.services.providers import get_provider
from app.services.supervisor_sessions import charter, service
from tests.supervisor_sessions.test_launch import _api, _command, _launch, env as env
from tests.supervisor_sessions.test_stop_restart import _change, _fake_runtime, _resumed_command
from tests.users.test_user_sessions import signin_config as signin_config

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("signin_config")]
ROOT = Path(__file__).resolve().parents[3]
HARNESSES = ("claude-code", "codex-cli")
MODES = ("unattended", "ask", "full_access")
API_COMMAND = f"{sys.executable} {Path(mail_install.shim_path()).with_name('supervisor_api.py')}"
each_launch = pytest.mark.parametrize("provider, mode", [(harness, mode) for harness in HARNESSES for mode in MODES])


def _given(command, provider):
    """The instructions in a harness command, as the harness reads them."""
    if provider == "claude-code":
        assert command.count("--append-system-prompt") == 1
        return command[command.index("--append-system-prompt") + 1]
    [value] = [part for option, part in zip(command, command[1:])
               if option == "--config" and part.startswith("developer_instructions=")]
    assert "\n" not in value
    return tomllib.loads(value)["developer_instructions"]


def _reserved(text):
    """The first numbered list after the words "reserved actions"."""
    return re.findall(r"^\d+\. .+$", text[re.search("reserved actions", text, re.IGNORECASE).start():], re.MULTILINE)


@each_launch
async def test_charter_reaches_claude_and_codex_commands(env, monkeypatch, provider, mode):
    command, _ = await _command(env, monkeypatch, provider, mode)
    assert _given(command, provider) == charter.charter(provider, mode, API_COMMAND)
    # tmux refuses a command of 16 KiB. Reserve space for longer paths and names.
    assert len(shlex.join(command).encode()) < 12 * 1024


@each_launch
async def test_resume_passes_the_charter(env, monkeypatch, provider, mode):
    command, _ = await _resumed_command(env, monkeypatch, provider, mode)
    assert _given(command, provider) == charter.charter(provider, mode, API_COMMAND)
    # tmux refuses a command of 16 KiB. The rest of this space is for longer paths and names.
    assert len(shlex.join(command).encode()) < 12 * 1024


@each_launch
async def test_charter_is_under_8000_bytes(provider, mode):
    text = charter.charter(provider, mode, API_COMMAND)
    assert 3000 < len(text.encode()) < 8000 and "Never send a secret by chat, also not in a file." in text


async def test_the_script_path_is_filled_in():
    text = charter.charter("claude-code", "unattended", API_COMMAND)
    assert f"use `{API_COMMAND}`" in text and not re.search(r"\{\w+\}", text)
    # The limited mode allows only this exact command, so the charter must name the same one.
    assert f"Bash({API_COMMAND} *)" in service.CLAUDE_UNATTENDED_TOOLS


async def test_charter_names_existing_tools():
    text = charter.charter("claude-code", "ask", API_COMMAND)
    catalog = (ROOT / "backend/app/services/tool_catalog_schemas.json").read_text()
    named = set(re.findall(r"synth_city_\w+", text))
    assert named == {"synth_city_reply_to_owner", "synth_city_claim_confirmation"}
    for name in [*named, "progress", "final", "confirmation_request", "unprompted", "idempotency_key"]:
        assert f"`{name}`" in text and f'"{name}"' in catalog, name
    # What the charter says about a chat message is what the terminal gets.
    now = datetime(2026, 12, 27, 12)
    message = ConversationMessage(reference="fixture", channel="slack", sent_at=now, body="Hello")
    shown = header.render(message, note=None, now=now)
    assert shown.startswith("[Synth City chat]") and "The owner's words" in shown
    note = header.confirmed("fixture", ConversationConfirmation(action="Release", target="v1"))
    assert note.startswith("The owner confirmed request ") and '"The owner confirmed request …"' in text
    assert "`[Synth City chat]`" in text and '"The owner\'s words"' in text and "`<pasted_content>`" in text
    # A claim right after the header can be too early. The charter names the answer of that case.
    assert "`conversation_confirmation_open`" in text
    assert '"conversation_confirmation_open"' in (ROOT / "backend/app/services/conversation/claims.py").read_text()


@pytest.mark.parametrize("provider", HARNESSES)
async def test_nothing_is_sent_after_a_confirmation_request(provider):
    """Any other message of the Supervisor cancels the request, so its charter must not ask for a final."""
    text = charter.charter(provider, "ask", API_COMMAND)
    section = text[text.index("**Before a reserved action.**"):text.index("**The reserved actions.**")]
    assert "send nothing else to the chat, also no `final`, until your owner writes" in section
    assert "Anything you send cancels the request." in section


async def test_guide_and_charter_have_the_same_list():
    text = charter.charter("codex-cli", "ask", API_COMMAND)
    actions = _reserved(text[text.index("**The reserved actions.**"):])
    assert [int(line.split(".")[0]) for line in actions] == list(range(1, 11))
    guide = (ROOT / "docs/guide/supervisor-guide.md").read_text()
    assert _reserved(guide[guide.index("### Reserved actions"):])[:10] == actions


async def test_limits_table_covers_every_mode_and_harness():
    labels = {"unattended": "Work without asking", "ask": "Ask in the terminal", "full_access": "Full access"}
    names = {"claude-code": "Claude Code", "codex-cli": "Codex CLI"}
    # frontend/tests/docs-links.test.ts checks that the web page's link finds this heading.
    guide = (ROOT / "docs/guide/supervisor-guide.md").read_text()
    section = guide.split("\n## Permission limits\n", 1)[1].split("\n## ")[0]
    header, _, *rows = [[cell.strip() for cell in line.strip("|").split("|")]
                        for line in section.splitlines() if line.startswith("|")]
    columns = set(header[1:])
    for mode in ALLOWABLE_PERMISSION_MODES:
        for harness in HARNESSES:
            assert {labels[mode], f"{labels[mode]}, {names[harness]}"} & columns, (mode, harness)
    assert rows and all(len(row) == len(header) and all(row) for row in rows)


async def test_mode_text_for_each_mode_and_harness():
    given = {(harness, mode): charter.charter(harness, mode, API_COMMAND) for harness in HARNESSES for mode in MODES}
    for (harness, mode), text in given.items():
        assert ("without permission prompts" in text) == (mode == "unattended")
        assert ("You stop at a permission prompt" in text) == (mode == "ask")
        assert ("Nothing is refused" in text) == (mode == "full_access")
        assert ("You cannot open question screens" in text) == ((harness, mode) == ("claude-code", "unattended"))
    # What runs without a question in `ask`. Codex can only read there.
    for harness, free in (("claude-code", "reads in your checkout"), ("codex-cli", "commands that only read")):
        assert f"What your owner's settings already allow, and {free}, need no prompt." in given[harness, "ask"]
    assert "Read-only commands also run. Every other command is refused" in given["claude-code", "unattended"]
    assert "You cannot commit, run `git add` or create a branch" in given["codex-cli", "unattended"]
    # The limited mode names exactly the git commands that its list allows.
    named = re.search(r"`git` only with ([a-z, ]+), `gh`", given["claude-code", "unattended"]).group(1)
    allowed = [rule.split()[1] for rule in service.CLAUDE_UNATTENDED_TOOLS if rule.startswith("Bash(git ")]
    assert named.replace(" and ", ", ").split(", ") == allowed
    with pytest.raises(KeyError):
        charter.charter("claude-code", "fixture-mode", API_COMMAND)  # no launch with a charter that hides its limits


async def test_codex_charter_says_it_cannot_commit():
    assert "You cannot commit" in charter.charter("codex-cli", "unattended", API_COMMAND)
    assert "You cannot commit" not in charter.charter("claude-code", "unattended", API_COMMAND)


async def _resume(env, monkeypatch, row):
    records = Mock(spec=service.HarnessRecords)
    records.claude_session_exists.return_value = True
    async with env.sessions() as db:
        return await service.restart(db, env.principal, row.id, service.SupervisorRestart(mode="resume"),
                                     probe=_fake_runtime(env, row, monkeypatch), spawner=env.spawner, records=records)


def _claude(env):
    return env.payload.model_copy(update={"provider": "claude-code"})


async def test_fresh_launch_sets_the_chat_revision(env, monkeypatch):
    assert worker.CHAT_REVISION == charter.CHAT_REVISION  # the number that a delivery asks for
    old = await _launch(env, payload=_claude(env))
    assert old.chat_revision == charter.CHAT_REVISION
    await _change(env, old, chat_revision=None)
    async with env.sessions() as db:  # a fresh start after an old conversation
        new = await service.restart(db, env.principal, old.id, service.SupervisorRestart(mode="plain"),
                                    probe=_fake_runtime(env, old, monkeypatch), spawner=env.spawner)
    assert new.launch_mode == "plain" and new.chat_revision == charter.CHAT_REVISION


async def test_resume_of_an_old_conversation_keeps_no_revision(env, monkeypatch):
    row = await _launch(env, payload=_claude(env))
    await _change(env, row, chat_revision=None)
    new = await _resume(env, monkeypatch, row)
    async with env.sessions() as db:
        stored = await db.get(SupervisorSession, new.id)
    assert stored.launch_mode == "resume" and stored.state == "running" and stored.chat_revision is None


async def test_resume_of_a_new_conversation_keeps_it(env, monkeypatch):
    row = await _launch(env, payload=_claude(env))
    # A later release raised the number: the conversation still has the rules that it was started with.
    monkeypatch.setattr(service, "CHAT_REVISION", charter.CHAT_REVISION + 1)
    assert (await _resume(env, monkeypatch, row)).chat_revision == charter.CHAT_REVISION


async def test_team_agents_do_not_get_it(tmp_path):
    for provider in HARNESSES:
        # Not even a stored option of a team slot can set instructions, or the mode of a Supervisor.
        slot = AgentTeamSlot(provider=provider, repo_path=str(tmp_path),
                             launch_options={"instructions": "fixture-text", "ask_permissions": True})
        options = agent_team_service._spawn_options_for_slot(slot, prompt=None)
        command = get_provider(provider).build_spawn_command(options)
        assert options.instructions is None and options.ask_permissions is False
        assert not {"--permission-mode", "--ask-for-approval", 'approvals_reviewer="user"'} & set(command)
        assert not [part for part in command if "append-system-prompt" in part or "developer_instructions" in part]


async def test_session_answer_says_whether_chat_is_ready(env, monkeypatch):
    monkeypatch.setattr(settings, "supervisor_permission_modes", "ask")
    url = "/api/v1/supervisor-sessions"
    async with _api(env, monkeypatch) as (client, owner, *_):
        launched = await client.post(url, json=env.payload.model_dump(), headers=owner)
        assert launched.status_code == 201 and launched.json()["chat_ready"] is True
        row = await _row(env, launched.json()["id"])
        for revision in (charter.CHAT_REVISION, None, 0, charter.CHAT_REVISION + 1):
            await _change(env, row, chat_revision=revision)
            [listed] = (await client.get(url, headers=owner)).json()
            detail = (await client.get(f"{url}/{row.id}", headers=owner)).json()
            assert listed["chat_ready"] is detail["chat_ready"] is (revision == charter.CHAT_REVISION)
            assert "chat_revision" not in json.dumps([listed, detail])


async def _row(env, session_id):
    async with env.sessions() as db:
        return await db.get(SupervisorSession, session_id)
