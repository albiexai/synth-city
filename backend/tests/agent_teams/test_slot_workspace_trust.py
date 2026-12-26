"""Slot trust provisioning through a synthetic restricted helper."""
from __future__ import annotations

import asyncio
import importlib
import json
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.database import Base, _run_sqlite_compat_migrations
from app.models.database import AgentTeamSlot
from app.models.schemas import AgentTeamLaunchRequest, AgentTeamPresetCreate, AgentTeamSlotCreate, AgentTeamSlotUpdate
from app.services.agent_team_service import agent_team_service
from app.services.agent_config_settings import AgentConfigSettings


@pytest.fixture
def helper():
    return importlib.import_module("app.services.agent_config_client")


@pytest.mark.invariant
@pytest.mark.parametrize("scenarios", [
    pytest.param((
        (0, {"ok": True, "changed": True}, True),
        (0, {"ok": True, "changed": False}, False),
    ), id="successful_typed_result"),
    pytest.param((
        (75, {"ok": False, "error": "agent_config_busy"}, "busy"),
    ), id="busy_result"),
    pytest.param((
        (1, {"ok": True, "changed": True}, "refused"),
        (75, {"ok": False, "error": "unexpected"}, "refused"),
        (1, {"ok": False, "error": "agent_config_busy"}, "refused"),
    ), id="exit_and_result_disagree"),
    pytest.param((
        (75, {"ok": False, "error": "agent_config_busy", "extra": True}, "refused"),
        (0, {"ok": True, "changed": 1}, "refused"),
    ), id="invalid_schema"),
])
def test_fixed_helper_command_and_typed_response(helper, scenarios):
    for status, result, outcome in scenarios:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(type(settings), "agent_config", property(lambda _: AgentConfigSettings()))
            def run(argv, **kwargs):
                assert argv == ["/usr/bin/sudo", "-n", "-u", "deckproduct", "--",
                                "/opt/albiex-synth-city-product/libexec/agent-config"]
                assert json.loads(kwargs["input"]) == {
                    "operation": "folder_trust", "provider": "codex-cli", "folder": "/work/example path",
                }
                assert kwargs["timeout"] > 0 and kwargs.get("shell", False) is False
                assert kwargs["cwd"] == "/"
                assert kwargs["env"] == {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"}
                return subprocess.CompletedProcess(argv, status, json.dumps(result) + "\n", "private fixture")
            monkeypatch.setattr(helper.subprocess, "run", run)
            if outcome == "busy":
                with pytest.raises(helper.AgentConfigBusy):
                    helper.prepare_workspace_trust_via_helper("codex-cli", "/work/example path")
            elif outcome == "refused":
                with pytest.raises(helper.AgentConfigError, match="Workspace trust could not be prepared") as failure:
                    helper.prepare_workspace_trust_via_helper("codex-cli", "/work/example path")
                assert "private fixture" not in str(failure.value)
            else:
                assert helper.prepare_workspace_trust_via_helper("codex-cli", "/work/example path") is outcome


@pytest.fixture
def integrated_helper(monkeypatch, tmp_path):
    policy = AgentConfigSettings(agent_config_work_root=str(tmp_path.parent))
    monkeypatch.setattr(type(settings), "agent_config", property(lambda _: policy))
    monkeypatch.setattr(settings, "team_workspace_trust_helper_enabled", True)
    calls = []
    errors = []

    def prepare(provider, folder):
        calls.append((provider, folder))
        if errors and (error := errors.pop(0)):
            raise error()
        return True

    monkeypatch.setattr("app.services.agent_team_service.prepare_workspace_trust_via_helper", prepare)
    return calls, errors


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_slot_creation_and_actual_binding_changes_prepare_trust(db, tmp_path, integrated_helper):
    calls, _ = integrated_helper
    other = tmp_path / "other"
    other.mkdir()
    request = AgentTeamSlotCreate(display_name="Builder", provider="codex-cli", repo_path=str(tmp_path))
    preset = await agent_team_service.create_preset(db, AgentTeamPresetCreate(name="Trust team", slots=[request]))
    assert preset.slots[0].workspace_trust_status == "ready"
    preset = await agent_team_service.add_slot(db, preset.id, request.model_copy(update={"display_name": "Verifier"}))
    slot = preset.slots[-1]
    assert slot.workspace_trust_status == "ready"
    await agent_team_service.update_slot(db, slot.id, AgentTeamSlotUpdate(role="Verifier"))
    updated = await agent_team_service.update_slot(db, slot.id, AgentTeamSlotUpdate(repo_path=str(other)))
    assert updated.slots[-1].workspace_trust_status == "ready"
    await agent_team_service.update_slot(db, slot.id, AgentTeamSlotUpdate(provider="claude-code"))
    assert calls == [("codex-cli", str(tmp_path)), ("codex-cli", str(tmp_path)),
                     ("codex-cli", str(other)), ("claude-code", str(other))]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_busy_persists_and_launch_retries_before_spawning(db, tmp_path, integrated_helper, helper, monkeypatch):
    calls, errors = integrated_helper
    errors.extend([helper.AgentConfigBusy, helper.AgentConfigBusy, None, helper.AgentConfigError])
    created = await agent_team_service.create_preset(db, AgentTeamPresetCreate(
        name="Busy team",
        slots=[AgentTeamSlotCreate(display_name="Builder", provider="claude-code", repo_path=str(tmp_path))],
    ))
    slot = created.slots[0]
    assert slot.workspace_trust_status == "pending"
    spawn_calls = []
    item = SimpleNamespace(slot_id=slot.id, action="spawn", warnings=[])
    plan = SimpleNamespace(can_launch=True, plan_hash="fixture", items=[item],
                           reuse_count=0, adopt_count=0, spawn_count=1, skipped_count=0, blocked_count=0)
    monkeypatch.setattr(agent_team_service, "plan_launch", AsyncMock(return_value=plan))
    monkeypatch.setattr(agent_team_service, "_bootstrap_prompt", AsyncMock(return_value=None))

    def spawn(provider, options, *, workspace_trust_prepared, **kwargs):
        spawn_calls.append((provider, options.directory, workspace_trust_prepared))
        return {"session_name": "fixture", "tmux_target": "fixture:0.0"}

    monkeypatch.setattr("app.services.agent_team_service.spawn_session", spawn)
    request = AgentTeamLaunchRequest(skip_plan_confirmation=True, reuse_existing=False)
    busy = await agent_team_service.launch(db, created.id, request)
    assert busy.items[0].block_code == "agent_config_busy"
    assert not spawn_calls
    assert (await agent_team_service.get_preset(db, created.id)).slots[0].workspace_trust_status == "pending"

    spawned = await agent_team_service.launch(db, created.id, request)
    assert spawned.items[0].status == "pending_registration"
    assert spawn_calls == [("claude-code", str(tmp_path), True)]
    assert (await agent_team_service.get_preset(db, created.id)).slots[0].workspace_trust_status == "ready"

    override = tmp_path / "override"
    override.mkdir()
    refused = await agent_team_service.launch(db, created.id, request.model_copy(
        update={"repo_path_override": str(override)},
    ))
    assert refused.items[0].block_code == "agent_config_refused"
    assert len(spawn_calls) == 1
    assert (await agent_team_service.get_preset(db, created.id)).slots[0].workspace_trust_status == "ready"
    assert calls == [("claude-code", str(tmp_path))] * 3 + [("claude-code", str(override))]

    await agent_team_service.launch(db, created.id, request)
    assert spawn_calls[-1] == ("claude-code", str(tmp_path), False)
    assert len(calls) == 4

    original_binding = await db.get(AgentTeamSlot, slot.id)
    await db.execute(update(AgentTeamSlot).where(AgentTeamSlot.id == slot.id).values(
        repo_path=str(override),
    ).execution_options(synchronize_session=False))
    await db.commit()
    assert original_binding.repo_path == str(tmp_path)
    stale = await agent_team_service.launch(db, created.id, request)
    assert stale.items[0].error == "The slot workspace changed. Review a new launch plan."
    assert len(spawn_calls) == 2 and len(calls) == 4


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_older_slots_can_be_read_after_compatible_sqlite_upgrade(db, tmp_path):
    created = await agent_team_service.create_preset(db, AgentTeamPresetCreate(
        name="Older team",
        slots=[AgentTeamSlotCreate(display_name="Builder", provider="codex-cli", repo_path=str(tmp_path))],
    ))
    await db.execute(text("ALTER TABLE agent_team_slots DROP COLUMN workspace_trust_status"))
    await db.execute(text("ALTER TABLE agent_team_slots DROP COLUMN workspace_trust_target"))
    await db.commit()
    async with db.bind.connect() as connection:
        await _run_sqlite_compat_migrations(connection)
        await connection.commit()
    db.expire_all()
    current = await agent_team_service.get_preset(db, created.id)
    assert current.slots[0].id == created.slots[0].id
    assert current.slots[0].workspace_trust_status is None


@pytest.mark.invariant
def test_unexpected_helper_output_fails_closed(helper):
    for reply in (
        '{"ok": true, "changed": true}\nother output\n',
        '{"ok": 0, "error": "agent_config_busy"}\n',
    ):
        with pytest.MonkeyPatch.context() as monkeypatch:
            status = 0 if "true" in reply else 75
            monkeypatch.setattr(helper.subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(argv, status, reply, ""))
            with pytest.raises(helper.AgentConfigError) as caught:
                helper.prepare_workspace_trust_via_helper("claude-code", "/work/example")
            assert caught.value.code == "agent_config_refused"


@pytest.mark.invariant
def test_dedicated_spawn_requires_prepared_trust_for_the_same_directory(helper, monkeypatch, tmp_path):
    from app.services.agent_bridge import spawn
    from app.services.providers.base import SpawnCommandOptions

    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(settings, "team_workspace_trust_helper_enabled", True)
    monkeypatch.setattr(spawn, "prepare_workspace_trust", lambda *args: pytest.fail("local writer fallback"))
    monkeypatch.setattr(spawn.subprocess, "run", lambda *args, **kwargs: pytest.fail("tmux spawn before trust"))
    for directory, prepared in ((target, None), (link, False)):
        with pytest.raises(helper.AgentConfigError):
            spawn.spawn_session(
                "codex-cli", SpawnCommandOptions(directory=str(directory), mode="plain"),
                extra_env={"SYNTH_CITY_TEAM_SLOT_ID": "1"}, workspace_trust_prepared=prepared,
            )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_claude_can_launch_a_trusted_linked_worktree_while_the_helper_is_busy(
    db, tmp_path, integrated_helper, helper, monkeypatch,
):
    calls, errors = integrated_helper
    primary = tmp_path / "primary"
    worktree = tmp_path / "dispatch"
    subprocess.run(["git", "init", "-q", str(primary)], check=True)
    subprocess.run(["git", "-C", str(primary), "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-q", "--allow-empty", "-m", "fixture"], check=True)
    subprocess.run(["git", "-C", str(primary), "worktree", "add", "-q", "--detach", str(worktree)], check=True)
    slot_input = AgentTeamSlotCreate(display_name="Builder", provider="claude-code", repo_path=str(primary))
    created = await agent_team_service.create_preset(db, AgentTeamPresetCreate(
        name="Shared checkout", slots=[slot_input],
    ))
    ready = created.slots[0]
    assert ready.workspace_trust_status == "ready"
    errors.extend([helper.AgentConfigBusy, helper.AgentConfigBusy])
    widened = await agent_team_service.add_slot(db, created.id, slot_input.model_copy(update={"display_name": "Other"}))
    other = widened.slots[-1]
    assert other.workspace_trust_status == "pending"

    def plan_for(slot):
        item = SimpleNamespace(slot_id=slot.id, action="spawn", warnings=[])
        return SimpleNamespace(can_launch=True, plan_hash="fixture", items=[item],
                               reuse_count=0, adopt_count=0, spawn_count=1, skipped_count=0, blocked_count=0)

    plan = AsyncMock(return_value=plan_for(ready))
    monkeypatch.setattr(agent_team_service, "plan_launch", plan)
    monkeypatch.setattr(agent_team_service, "_bootstrap_prompt", AsyncMock(return_value=None))
    launches = []

    def spawn(_provider, options, *, workspace_trust_prepared, **kwargs):
        launches.append((options.directory, workspace_trust_prepared))
        return {"session_name": "fixture"}

    monkeypatch.setattr("app.services.agent_team_service.spawn_session", spawn)
    request = AgentTeamLaunchRequest(skip_plan_confirmation=True, reuse_existing=False, slot_ids=[ready.id],
                                    repo_path_override=str(worktree))
    launch = await agent_team_service.launch(db, created.id, request)
    assert launch.items[0].status == "pending_registration"
    assert launches == [(str(worktree), False)]

    plan.return_value = plan_for(other)
    launch = await agent_team_service.launch(db, created.id, request.model_copy(
        update={"slot_ids": [other.id], "repo_path_override": None},
    ))
    assert launch.items[0].status == "pending_registration"
    assert launches[-1] == (str(primary), False)
    assert calls == [("claude-code", str(primary))] * 2
    assert errors == [helper.AgentConfigBusy]
    persisted = await agent_team_service.get_preset(db, created.id)
    assert persisted.slots[-1].workspace_trust_status == "ready"

    alias = tmp_path / "linked-alias"
    alias.symlink_to(worktree, target_is_directory=True)
    refused = await agent_team_service.launch(db, created.id, request.model_copy(
        update={"slot_ids": [other.id], "repo_path_override": str(alias)},
    ))
    assert refused.items[0].block_code == "agent_config_refused"
    assert len(launches) == 2 and len(calls) == 2


@pytest.mark.invariant
def test_controller_refuses_an_unsupported_provider_before_invoking_sudo(helper, monkeypatch):
    monkeypatch.setattr(helper.subprocess, "run", lambda *args, **kwargs: pytest.fail("sudo invoked"))
    with pytest.raises(helper.AgentConfigError):
        helper.prepare_workspace_trust_via_helper("antigravity-cli", "/work/example")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_changed_claude_checkout_does_not_produce_ready_evidence(db, tmp_path, integrated_helper, monkeypatch):
    calls, _ = integrated_helper
    first = str(tmp_path / "first")
    second = str(tmp_path / "second")
    resolve = iter([first, second])
    monkeypatch.setattr("app.services.agent_team_service.resolve_claude_checkout", lambda _path: next(resolve))
    preset = await agent_team_service.create_preset(db, AgentTeamPresetCreate(
        name="Moving checkout",
        slots=[AgentTeamSlotCreate(display_name="Builder", provider="claude-code", repo_path=str(tmp_path))],
    ))
    assert preset.slots[0].workspace_trust_status == "failed"
    assert calls == [("claude-code", str(tmp_path))]
    row = await db.get(AgentTeamSlot, preset.slots[0].id)
    assert row.workspace_trust_target is None
    monkeypatch.setattr(settings, "team_workspace_trust_helper_enabled", False)
    assert (await agent_team_service.get_preset(db, preset.id)).slots[0].workspace_trust_status is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_duplicate_codex_slot_prepares_trust_and_retries_a_distinct_dispatch(
    db, tmp_path, integrated_helper, helper, monkeypatch,
):
    calls, errors = integrated_helper
    directory = str(tmp_path)
    original = await agent_team_service.create_preset(db, AgentTeamPresetCreate(
        name="Original",
        slots=[AgentTeamSlotCreate(display_name="Builder", provider="codex-cli", repo_path=directory)],
    ))
    errors.append(helper.AgentConfigBusy)
    duplicate = await agent_team_service.duplicate_preset(db, original.id)
    slot = duplicate.slots[0]
    assert slot.id != original.slots[0].id
    assert slot.workspace_trust_status == "pending"
    assert calls == [("codex-cli", directory)] * 2
    assert (await agent_team_service.get_preset(db, duplicate.id)).slots[0].workspace_trust_status == "pending"

    plan = SimpleNamespace(
        can_launch=True, plan_hash="fixture", items=[SimpleNamespace(slot_id=slot.id, action="spawn", warnings=[])],
        reuse_count=0, adopt_count=0, spawn_count=1, skipped_count=0, blocked_count=0,
    )
    monkeypatch.setattr(agent_team_service, "plan_launch", AsyncMock(return_value=plan))
    monkeypatch.setattr(agent_team_service, "_bootstrap_prompt", AsyncMock(return_value=None))
    launches = []

    def spawn(provider, options, *, workspace_trust_prepared, **kwargs):
        launches.append((provider, options.directory, workspace_trust_prepared))
        return {"session_name": "fixture"}

    monkeypatch.setattr("app.services.agent_team_service.spawn_session", spawn)
    request = AgentTeamLaunchRequest(skip_plan_confirmation=True, reuse_existing=False, slot_ids=[slot.id])
    launched = await agent_team_service.launch(db, duplicate.id, request)
    assert launched.items[0].status == "pending_registration"
    assert (await agent_team_service.get_preset(db, duplicate.id)).slots[0].workspace_trust_status == "ready"

    workspace = tmp_path / "dispatch"
    workspace.mkdir()
    dispatch = request.model_copy(update={"repo_path_override": str(workspace)})
    errors.append(helper.AgentConfigBusy)
    busy = await agent_team_service.launch(db, duplicate.id, dispatch)
    assert busy.items[0].block_code == "agent_config_busy"
    assert launches == [("codex-cli", directory, True)]

    retry = await agent_team_service.launch(db, duplicate.id, dispatch)
    assert retry.items[0].status == "pending_registration"
    assert launches[-1] == ("codex-cli", str(workspace), True)
    assert calls == [("codex-cli", directory)] * 3 + [("codex-cli", str(workspace))] * 2
    assert (await agent_team_service.get_preset(db, duplicate.id)).slots[0].workspace_trust_status == "ready"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize(("change_binding", "slow_failure"), [
    (True, False),
    (False, False),
    (False, True),
], ids=["new-binding", "rename-ready", "rename-failed"])
async def test_slot_trust_provisioning_allows_a_second_update_to_commit(
    tmp_path, integrated_helper, helper, monkeypatch, change_binding, slow_failure,
):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'slot-trust.db'}", connect_args={"timeout": 0.2},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    slow_path = tmp_path / "slow"
    newer_path = tmp_path / "newer"
    slow_path.mkdir()
    newer_path.mkdir()
    loop = asyncio.get_running_loop()
    paused = asyncio.Event()
    resume = threading.Event()

    def prepare(provider, folder):
        if folder == str(slow_path):
            loop.call_soon_threadsafe(paused.set)
            assert resume.wait(timeout=10)
            if slow_failure:
                raise helper.AgentConfigError()
        if folder == str(newer_path):
            raise helper.AgentConfigError()
        return True

    monkeypatch.setattr("app.services.agent_team_service.prepare_workspace_trust_via_helper", prepare)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with sessions() as db:
            preset = await agent_team_service.create_preset(db, AgentTeamPresetCreate(
                name="Trust team",
                slots=[AgentTeamSlotCreate(display_name="Builder", provider="codex-cli", repo_path=str(tmp_path))],
            ))
            slot_id = preset.slots[0].id
            request = asyncio.create_task(
                agent_team_service.update_slot(db, slot_id, AgentTeamSlotUpdate(repo_path=str(slow_path)))
            )
            try:
                await asyncio.wait_for(paused.wait(), timeout=10)
                async with sessions() as writer:
                    current = await writer.get(AgentTeamSlot, slot_id)
                    assert current is not None
                    pending_binding = (current.repo_path, current.workspace_trust_status)
                    await writer.rollback()
                    update_request = (
                        AgentTeamSlotUpdate(repo_path=str(newer_path)) if change_binding
                        else AgentTeamSlotUpdate(display_name="Renamed")
                    )
                    newer = await agent_team_service.update_slot(writer, slot_id, update_request)
            finally:
                resume.set()
                first = await request

            assert pending_binding == (str(slow_path), "pending")
            if change_binding:
                assert newer.slots[0].workspace_trust_status == "failed"
                assert first.slots[0].repo_path == str(newer_path)
                assert first.slots[0].workspace_trust_status == "failed"
            else:
                assert newer.slots[0].workspace_trust_status == "pending"
                assert first.slots[0].display_name == "Renamed"
                assert first.slots[0].repo_path == str(slow_path)
                assert first.slots[0].workspace_trust_status == ("failed" if slow_failure else "ready")
    finally:
        await engine.dispose()
